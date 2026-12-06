"""
TradingEasy 登录后研报采集器。

该来源本质是第三方研究观点，不是原始新闻。采集时按报告中的“线索”拆分，
避免整篇长报告进入评分 prompt，同时显式标记低信任层级供下游识别。
"""

from __future__ import annotations

import logging
import hashlib
import json
import os
import re
from datetime import datetime, timedelta
from html.parser import HTMLParser
from itertools import islice
from typing import Dict, List
from urllib.parse import quote, urljoin

try:
    from utils.no_proxy_http import no_proxy_session
except ModuleNotFoundError:
    from legacy.utils.no_proxy_http import no_proxy_session

logger = logging.getLogger(__name__)

_SPACE_RE = re.compile(r"\s+")
_CLUE_PREFIX_RE = re.compile(r"^[^\w\u4e00-\u9fff]*线索\s*\d+\s*[：:]\s*")
_STAR_ONLY_RE = re.compile(r"^[★☆⭐🔥🔴🟡🟢\s]+$")
_EVIDENCE_KEY_LIMIT = 20
_EVIDENCE_PUBLIC_KEYS = frozenset({
    "cn", "us", "weekend", "items", "reports", "date", "filename",
    "insights", "stars", "summary", "title", "content", "gated", "tier",
})


def _evidence_key(key, index):
    # Dynamic names can themselves contain credentials; only fixed schema names
    # may survive in either stats or the nested shape.
    return key if key in _EVIDENCE_PUBLIC_KEYS else f"redacted_key_{index}"


def _evidence_keys(keys):
    return [_evidence_key(key, index) for index, key in
            enumerate(islice(keys, _EVIDENCE_KEY_LIMIT))]


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _clean_text(value: str) -> str:
    return _SPACE_RE.sub(" ", str(value or "")).strip()


class _ReportSectionParser(HTMLParser):
    """提取 h3 线索及其后、下一个 h2/h3 之前的正文。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.sections: List[Dict[str, str]] = []
        self._heading_level = ""
        self._heading_parts: List[str] = []
        self._current_title = ""
        self._current_parts: List[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag in ("h2", "h3"):
            self._flush_section()
            self._heading_level = tag
            self._heading_parts = []

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("script", "style") and self._skip_depth:
            self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag in ("h2", "h3") and self._heading_level == tag:
            heading = _clean_text(" ".join(self._heading_parts))
            self._current_title = heading if tag == "h3" else ""
            self._heading_level = ""
            self._heading_parts = []

    def handle_data(self, data):
        if self._skip_depth:
            return
        text = _clean_text(data)
        if not text:
            return
        if self._heading_level:
            self._heading_parts.append(text)
        elif self._current_title:
            self._current_parts.append(text)

    def close(self):
        super().close()
        self._flush_section()

    def _flush_section(self):
        if self._current_title:
            self.sections.append({
                "title": self._current_title,
                "content": _clean_text(" ".join(self._current_parts)),
            })
        self._current_title = ""
        self._current_parts = []


def parse_report_sections(html: str) -> List[Dict[str, str]]:
    parser = _ReportSectionParser()
    parser.feed(html or "")
    parser.close()
    return parser.sections


class TradingEasyCollector:
    BASE_URL = "https://report.tradingeasy.cn/"

    def __init__(self, *, enabled: bool | None = None):
        self.username = os.getenv("TRADINGEASY_USERNAME", "").strip()
        self.password = os.getenv("TRADINGEASY_PASSWORD", "")
        self.enabled = self._configured_enabled() if enabled is None else bool(enabled)
        self.timeout = max(5, _env_int("TRADINGEASY_TIMEOUT_SECONDS", 30))
        self.max_reports = max(1, _env_int("TRADINGEASY_MAX_REPORTS", 3))
        self.max_sections = max(1, _env_int("TRADINGEASY_MAX_SECTIONS_PER_REPORT", 8))
        self.max_content_chars = max(300, _env_int("TRADINGEASY_MAX_CONTENT_CHARS", 1800))
        self.max_age_hours = max(1, _env_int("TRADINGEASY_MAX_AGE_HOURS", 24))
        self.last_health: Dict[str, object] = {"status": "unknown", "reason": "not_collected"}

    @staticmethod
    def _configured_enabled() -> bool:
        """Read the explicit legacy source switch without treating missing credentials as a switch."""
        try:
            from config import NEWS_SOURCES
            return bool(NEWS_SOURCES.get("tradingeasy_report", True))
        except (ImportError, AttributeError):
            return True

    def _set_health(self, status: str, reason: str, **details) -> None:
        """Expose collection semantics without retaining credentials or response bodies."""
        self.last_health = {"status": status, "reason": reason, **details}

    @staticmethod
    def _response_is_auth_failure(response) -> bool:
        status_code = int(getattr(response, "status_code", 0) or 0)
        return status_code in {401, 403} or "/login" in str(getattr(response, "url", "") or "")

    @staticmethod
    def _failure_status(exc: Exception) -> tuple[str, str]:
        response = getattr(exc, "response", None)
        if response is not None and TradingEasyCollector._response_is_auth_failure(response):
            return "auth_failed", "authentication_rejected"
        if isinstance(exc, (TypeError, ValueError, KeyError, AttributeError)):
            return "parser_failed", f"{type(exc).__name__}"
        return "network_error", type(exc).__name__

    def collect(
        self,
        window_start: datetime | None = None,
        window_end: datetime | None = None,
    ) -> List[Dict]:
        """Collect reports inside the caller's news window.

        Direct callers retain the historical max_age_hours window when no bounds are
        provided, while NewsCollector supplies its shared collection window.
        """
        if not self.enabled:
            self._set_health("disabled", "disabled_by_config")
            return []
        if not self.username or not self.password:
            logger.info("  [TradingEasy研报] 未配置账号凭据，跳过")
            self._set_health("misconfigured", "credentials_not_configured")
            return []

        window_end = window_end or datetime.now()
        window_start = window_start or (window_end - timedelta(hours=self.max_age_hours))
        if window_start > window_end:
            logger.warning("  [TradingEasy研报] 时间窗无效，跳过")
            self._set_health("disabled", "invalid_collection_window")
            return []
        try:
            session = no_proxy_session()
            login = session.post(
                urljoin(self.BASE_URL, "login"),
                data={"username": self.username, "password": self.password},
                timeout=self.timeout,
                allow_redirects=True,
            )
            if self._response_is_auth_failure(login):
                logger.warning("  [TradingEasy研报] 登录失败，请检查本机环境变量中的账号凭据")
                self._set_health("auth_failed", "authentication_rejected")
                return []
            login.raise_for_status()

            preview = session.get(
                urljoin(self.BASE_URL, "api/reports-preview"),
                timeout=self.timeout,
            )
            if self._response_is_auth_failure(preview):
                self._set_health("auth_failed", "authentication_rejected")
                return []
            preview.raise_for_status()
            payload = preview.json()
            if not isinstance(payload, dict):
                self._set_health("parser_failed", "preview_payload_not_object",
                                 structure_evidence=_structure_evidence(payload))
                return []
            preview_stats = self._preview_payload_stats(payload)
            reports = self._recent_reports(payload, window_start, window_end)
            if not reports and preview_stats["structure_failed"]:
                self._set_health(
                    "parser_failed", "preview_structure_or_dates_unrecognized",
                    **preview_stats,
                    structure_evidence=_structure_evidence(payload),
                )
                return []

            items: List[Dict] = []
            seen = set()
            for report in reports[: self.max_reports]:
                filename = self._resolve_filename(report)
                if not filename:
                    preview_stats["structure_failed"] = True
                    preview_stats["missing_filename_count"] = preview_stats.get("missing_filename_count", 0) + 1
                    continue
                if filename in seen:
                    continue
                seen.add(filename)
                items.extend(self._collect_report(session, report))
        except Exception as exc:
            status, reason = self._failure_status(exc)
            self._set_health(status, reason)
            logger.warning("  [TradingEasy研报] 采集失败: %s", reason)
            return []

        if preview_stats["structure_failed"]:
            self._set_health(
                "parser_failed", "preview_structure_or_dates_unrecognized",
                report_count=len(reports), item_count=len(items), **preview_stats,
                structure_evidence=_structure_evidence(payload),
            )
        elif not reports:
            self._set_health(
                "reachable_no_new", "no_report_in_collection_window",
                report_count=0, **preview_stats,
            )
        elif not items:
            self._set_health(
                "parser_failed", "reports_present_but_no_sections_parsed",
                report_count=len(reports), item_count=0,
                structure_evidence=_structure_evidence(payload),
            )
        else:
            self._set_health("ok", "collected", report_count=len(reports), item_count=len(items))
        return items

    def _recent_reports(
        self, payload: dict, window_start: datetime, window_end: datetime
    ) -> List[Dict]:
        reports: List[Dict] = []
        for market in ("cn", "us", "weekend"):
            rows = payload.get(market)
            for raw in rows if isinstance(rows, list) else []:
                if not isinstance(raw, dict):
                    continue
                report_dt = self._parse_report_date(raw.get("date"))
                if report_dt and window_start <= report_dt <= window_end:
                    reports.append({**raw, "_market": market, "_datetime": report_dt})
        reports.sort(key=lambda item: item["_datetime"], reverse=True)
        return reports

    @classmethod
    def _preview_payload_stats(cls, payload: dict) -> Dict[str, object]:
        expected_keys_present = any(key in payload for key in ("cn", "us", "weekend"))
        invalid_container_keys = [
            key for key in ("cn", "us", "weekend")
            if key in payload and not isinstance(payload.get(key), list)
        ]
        raw_rows = []
        for key in ("cn", "us", "weekend"):
            value = payload.get(key)
            if isinstance(value, list):
                raw_rows.extend(row for row in value if isinstance(row, dict))
        parseable_dates = sum(
            1 for row in raw_rows if cls._parse_report_date(row.get("date")) is not None
        )
        unknown_nonempty_keys = [
            str(key) for key, value in payload.items()
            if key not in {"cn", "us", "weekend"} and not (key == "gated" and (value is None or isinstance(value, bool)))
            and not (key == "tier" and isinstance(value, str))
            and value not in (None, "", [], {})
        ]
        structure_failed = bool(
            not expected_keys_present
            or invalid_container_keys
            or unknown_nonempty_keys
            or any(not isinstance(row, dict) for key in ("cn", "us", "weekend")
                   for row in (payload.get(key) if isinstance(payload.get(key), list) else []))
            or len(raw_rows) > parseable_dates
        )
        return {
            "structure_failed": structure_failed,
            "raw_report_count": len(raw_rows),
            "parseable_date_count": parseable_dates,
            "invalid_date_count": len(raw_rows) - parseable_dates,
            "invalid_container_keys": _evidence_keys(iter(invalid_container_keys)),
            "unknown_nonempty_keys": _evidence_keys(iter(unknown_nonempty_keys)),
        }

    @staticmethod
    def _resolve_filename(report: Dict) -> str:
        from urllib.parse import urlsplit, unquote
        def candidate(value):
            if not isinstance(value, str):
                return ""
            try:
                name = os.path.basename(unquote(urlsplit(value).path))
            except ValueError:
                return ""
            return name if name.lower().endswith(".html") else ""
        name = candidate(report.get("filename"))
        if name:
            return name
        # cn field name remains unknown; use a shallow scan until a key-only fixture exists.
        for value in report.values():
            if isinstance(value, list):
                for row in value:
                    if isinstance(row, dict):
                        for key in ("filename", "file", "url", "path", "href"):
                            name = candidate(row.get(key))
                            if name:
                                return name
        return ""

    def _collect_report(self, session, report: Dict) -> List[Dict]:
        filename = self._resolve_filename(report)
        if not filename.lower().endswith(".html"):
            return []

        report_url = urljoin(self.BASE_URL, quote(filename))
        response = session.get(report_url, timeout=self.timeout)
        response.raise_for_status()
        sections = parse_report_sections(response.text)
        if not sections:
            sections = self._preview_fallback(report)

        market_label = "A股/港股" if report.get("_market") == "cn" else "海外市场"
        pub_time = report["_datetime"].strftime("%Y-%m-%d %H:%M:%S")
        items = []
        for section in sections[: self.max_sections]:
            title = _CLUE_PREFIX_RE.sub("", _clean_text(section.get("title", "")))
            content = _clean_text(section.get("content", ""))[: self.max_content_chars]
            if not title:
                continue
            items.append({
                "title": title,
                "content": (
                    f"[第三方研究观点·{market_label}，非原始事实源，需交叉验证] "
                    f"{content}"
                ),
                "source": "TradingEasy研报",
                "source_type": "third_party_research",
                "trust_level": "secondary",
                "pub_time": pub_time,
                "url": report_url,
            })
        return items

    @staticmethod
    def _preview_fallback(report: Dict) -> List[Dict[str, str]]:
        sections = []
        for insight in report.get("insights") or []:
            stars = _clean_text(insight.get("stars", ""))
            summary = _clean_text(insight.get("summary", ""))
            if stars and not _STAR_ONLY_RE.fullmatch(stars):
                title, content = stars, summary
            else:
                title, content = summary, stars
            if title:
                sections.append({"title": title, "content": content})
        return sections

    @staticmethod
    def _parse_report_date(value) -> datetime | None:
        text = _clean_text(value)
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue
        return None


def _structure_evidence(payload):
    """Retain bounded shape and fingerprint, never response values or credentials."""
    remaining_nodes = 80

    def shape(value, depth=0):
        nonlocal remaining_nodes
        remaining_nodes -= 1
        if depth >= 4:
            return {"type": type(value).__name__}
        if isinstance(value, dict):
            fields = {}
            for index, (key, item) in enumerate(islice(value.items(), _EVIDENCE_KEY_LIMIT)):
                if remaining_nodes <= 0:
                    break
                fields[_evidence_key(key, index)] = shape(item, depth + 1)
            return {"type": "object", "count": len(value), "fields": fields,
                    "omitted_count": len(value) - len(fields)}
        if isinstance(value, list):
            samples = []
            for item in value[:3]:
                if remaining_nodes <= 0:
                    break
                samples.append(shape(item, depth + 1))
            return {"type": "array", "count": len(value),
                    "sample_shapes": samples, "omitted_count": len(value) - len(samples)}
        return {"type": type(value).__name__}

    return {"captured_at": datetime.now().isoformat(timespec="seconds"),
            "endpoint": "api/reports-preview",
            "payload_sha256": hashlib.sha256(json.dumps(
                payload, sort_keys=True, ensure_ascii=True,
            ).encode("utf-8")).hexdigest(),
            "shape": shape(payload)}
