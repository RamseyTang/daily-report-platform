"""
cninfo_collector.py
巨潮资讯网采集器
- quickNews 接口返回空/非JSON时自动降级到公告列表
- 公告列表支持分页采集
"""

import logging
import os
import re
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List

logger   = logging.getLogger(__name__)

try:
    from utils.no_proxy_http import no_proxy_session
except Exception:  # pragma: no cover - 兼容以 legacy.* 包形式导入的测试环境
    from legacy.utils.no_proxy_http import no_proxy_session


# P1-5 修复：原版 TODAY_STR 模块导入时一次计算，进程跨午夜后 quickNews 的
# queryDate 仍然指向昨天，导致跨天后巨潮采集器拉的还是昨天的快讯/公告。
def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


# 旧别名仅向后兼容；运行时不读
TODAY_STR = _today_str()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.cninfo.com.cn/",
    "Accept":  "application/json, text/plain, */*",
}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


class CninfoCollector:
    BASE = "https://www.cninfo.com.cn"
    STOCK_LIST_URL = BASE + "/new/data/szse_stock.json"
    # ``szse_stock.json`` currently returns the all-market list.  Keep a
    # conservative floor so a transient partial response does not silently
    # shrink the universe.
    ALL_MARKET_STOCK_MIN = 4000

    def __init__(self):
        self.session = no_proxy_session()
        self.session.headers.update(HEADERS)
        self.last_announcement_meta: Dict[str, Any] = {
            "complete": True,
            "pages_fetched": 0,
            "pages_expected": 0,
            "stop_reason": "not_started",
            "partitions": [],
        }

    # ──────────────────────────────────────────────────────────
    def collect_news(
        self,
        window_start: datetime = None,
        window_end: datetime = None,
    ) -> List[Dict[str, Any]]:
        """采集当前快讯，并按增量时间窗补充公告列表。

        老逻辑是 quickNews 只要返回少量数据就直接 return，导致完整公告分页被跳过。
        现在两路都采，最后按标题/链接合并；如果公告接口异常，quickNews 仍可兜底。
        """
        quick_news = self._try_quick_news()
        announcements: List[Dict[str, Any]] = []
        if os.getenv("CNINFO_INCLUDE_ANNOUNCEMENTS", "1").lower() not in ("0", "false", "no", "off"):
            if quick_news:
                logger.info("  [巨潮] 快讯已有数据，继续补充公告列表")
            else:
                logger.info("  [巨潮] 快讯接口无数据，降级到公告列表")
            announcements = self._collect_announcements_today(window_start, window_end)
        merged = self._merge_news(quick_news + announcements)
        logger.info(
            f"  [巨潮] 合并后 {len(merged)} 条"
            f"（快讯{len(quick_news)} / 公告{len(announcements)}）"
        )
        return merged

    @staticmethod
    def _merge_news(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        merged: List[Dict[str, Any]] = []
        seen = set()
        for item in items:
            title = str(item.get("title") or "").strip()
            url = str(item.get("url") or "").strip()
            key = url or title
            if not key or key in seen:
                continue
            seen.add(key)
            merged.append(item)
        return merged

    def _try_quick_news(self) -> List[Dict]:
        """
        巨潮快讯接口。
        注意：该接口在非交易日或盘后常返回空body/HTML，需做健壮处理。
        """
        urls_to_try = [
            # 格式1：带 queryDate 参数（P1-5：每次调用动态求值）
            (
                f"{self.BASE}/new/commonUrl/quickNews",
                {"url": "/disclosure/quickNews", "queryDate": _today_str()},
            ),
            # 格式2：直接路径（部分版本）
            (
                f"{self.BASE}/new/index/queryQuickNews",
                {"queryDate": _today_str(), "pageSize": 50},
            ),
        ]
        for url, params in urls_to_try:
            try:
                resp = self.session.get(url, params=params, timeout=10)
                if resp.status_code != 200 or not resp.text.strip():
                    continue
                # 尝试解析JSON
                try:
                    data = resp.json()
                except ValueError:
                    # 返回了HTML或空内容，跳过
                    logger.debug(f"  [巨潮快讯] 非JSON响应，跳过: {url}")
                    continue

                # data 可能是 list 或 dict{data: list}
                if isinstance(data, list):
                    items = data
                elif isinstance(data, dict):
                    items = (data.get("data") or data.get("list") or
                             data.get("quickNewsList") or [])
                else:
                    items = []

                news = []
                for item in items:
                    title = str(item.get("title", item.get("TITLE", ""))).strip()
                    if not title:
                        continue
                    ts = item.get("publishTime", item.get("PUBLISHTIME",
                                  item.get("createTime", 0)))
                    try:
                        ptime = datetime.fromtimestamp(
                            int(ts) / (1000 if int(ts) > 1e10 else 1)
                        ).strftime("%Y-%m-%d %H:%M:%S")
                    except Exception:
                        ptime = _today_str() + " 00:00:00"
                    news.append({
                        "title":    title,
                        "content":  str(item.get("content", item.get("CONTENT", title)))[:500],
                        "pub_time": ptime,
                        "source":   "巨潮快讯",
                        "url":      self.BASE + str(item.get("url", item.get("linkUrl", ""))),
                    })
                if news:
                    logger.info(f"  [巨潮快讯] 采集 {len(news)} 条")
                    return news
            except Exception as e:
                logger.debug(f"  [巨潮快讯] {url} 失败: {e}")
        return []

    # ──────────────────────────────────────────────────────────
    def get_all_stocks(self, exclude_st: bool = True) -> List[Dict[str, str]]:
        # CNInfo's historical ``szse_stock.json`` name is misleading: it now
        # returns the all-market stock universe.  Treat that as the single
        # source of truth when it has a plausible full-market size.  Calling
        # the stale sse/bse endpoints on every run only creates warnings and
        # used to overwrite all market labels with "深市".
        stocks = self._fetch_stock_json(self.STOCK_LIST_URL, market=None)
        if len(stocks) >= self.ALL_MARKET_STOCK_MIN:
            logger.info("  [全市场股票] 单一巨潮源 %s 只", len(stocks))
        else:
            logger.warning(
                "  [全市场股票] 主源仅 %s 只，低于完整阈值 %s，启用兼容回退",
                len(stocks), self.ALL_MARKET_STOCK_MIN,
            )
            for url, market in [
                ("https://www.cninfo.com.cn/new/data/sse_stock.json", "沪市"),
                ("https://www.cninfo.com.cn/new/data/bse_stock.json", "北交所"),
            ]:
                stocks.extend(self._fetch_stock_json(url, market))

        stocks = self._dedupe_stocks(stocks)
        if not self.is_complete_stock_list(stocks, self.ALL_MARKET_STOCK_MIN):
            counts = self._stock_market_counts(stocks)
            logger.error("  [全市场股票] 最终列表不完整，拒绝作为股票池: %s", counts)
            return []

        if exclude_st:
            before = len(stocks)
            stocks = [s for s in stocks
                      if not any(kw in s.get("name", "").upper()
                                 for kw in ["ST", "退市", "退", "B股"])]
            logger.info(f"  [全量股票] {before} 只 → 去ST后 {len(stocks)} 只")
        return stocks

    @classmethod
    def _stock_market_counts(cls, stocks: List[Dict]) -> Dict[str, int]:
        counts = {"沪市": 0, "深市": 0, "北交所": 0, "未知": 0}
        for stock in stocks or []:
            market = cls._market_from_code(str(stock.get("code") or ""))
            counts[market] = counts.get(market, 0) + 1
        counts["total"] = sum(value for key, value in counts.items() if key != "total")
        return counts

    @classmethod
    def is_complete_stock_list(cls, stocks: List[Dict], minimum: int = None) -> bool:
        counts = cls._stock_market_counts(stocks)
        total = counts["total"]
        required = cls.ALL_MARKET_STOCK_MIN if minimum is None else int(minimum)
        if total < required:
            return False
        # Small fixtures deliberately lower ALL_MARKET_STOCK_MIN; production lists
        # must also prove that no entire exchange disappeared.
        if required < 1000:
            return True
        return bool(
            counts["沪市"] >= int(total * 0.30)
            and counts["深市"] >= int(total * 0.35)
            and counts["北交所"] >= int(total * 0.03)
        )

    @staticmethod
    def _market_from_code(code: str) -> str:
        """Infer the exchange from CNInfo's six-digit stock code."""
        if code.startswith(("43", "83", "87", "88", "92")):
            return "北交所"
        if code.startswith(("6", "9")):
            return "沪市"
        if code.startswith(("0", "2", "3")):
            return "深市"
        return "未知"

    @staticmethod
    def _dedupe_stocks(stocks: List[Dict]) -> List[Dict]:
        """Choose one current security per corporate identity without trusting source order."""
        unique: List[Dict] = []
        seen_codes = set()
        for stock in stocks:
            code = str(stock.get("code") or "").strip()
            if not code or code in seen_codes:
                continue
            seen_codes.add(code)
            unique.append(dict(stock))

        groups: Dict[str, List[Dict]] = {}
        order: List[str] = []
        for stock in unique:
            org_id = str(stock.get("org_id") or "").strip()
            key = f"org:{org_id}" if org_id else f"code:{stock['code']}"
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(stock)

        def priority(item: Dict) -> int:
            code = str(item.get("code") or "")
            if code.startswith("92"):
                return 50
            if code.startswith(("0", "3", "6")):
                return 40
            if code.startswith(("43", "83", "87", "88")):
                return 30
            if code.startswith(("2", "9")):
                return 10
            return 0

        result: List[Dict] = []
        for key in order:
            members = groups[key]
            current = dict(max(members, key=priority))
            code = str(current.get("code") or "")
            aliases = []
            for member in members:
                alias = str(member.get("code") or "")
                if alias and alias != code and alias not in aliases:
                    aliases.append(alias)
            org_id = str(current.get("org_id") or "").strip()
            legacy_match = re.fullmatch(r"gfbj0(\d{6})", org_id)
            if code.startswith("92") and legacy_match:
                alias = legacy_match.group(1)
                if alias != code and alias not in aliases:
                    aliases.append(alias)
            current["market"] = CninfoCollector._market_from_code(code)
            if aliases:
                current["legacy_codes"] = aliases
            result.append(current)
        return result

    def _fetch_stock_json(self, url: str, market: str = None) -> List[Dict]:
        try:
            resp = self.session.get(url, timeout=10)
            stock_list = resp.json().get("stockList", [])
            result = []
            for s in stock_list:
                code = str(s.get("code", s.get("CODES", ""))).strip()
                name = str(s.get("zwjc", s.get("SNAME", s.get("name", "")))).strip()
                if code and name:
                    result.append({
                        "code": code, "name": name,
                        "org_id": str(s.get("orgId", "")),
                        "industry": str(s.get("industry", "")),
                        "market": market or self._market_from_code(code),
                    })
            logger.info("  [%s] %s 只", market or "全市场", len(result))
            return result
        except Exception as e:
            logger.warning("  [%s股票列表] 失败: %s", market or "全市场", e)
            return []

    # ──────────────────────────────────────────────────────────
    def _collect_announcements_today(
        self,
        window_start: datetime = None,
        window_end: datetime = None,
        pages: int = None,
    ) -> List[Dict]:
        """时间窗内全量公告（POST分页）。

        巨潮该接口实际最大稳定 pageSize 是 30；传 50 会出现“每页都返回第一页”
        的异常表现，导致翻到 pages 上限但去重后只有 30 条。
        默认最多 100 页作为保护，但优先按接口返回的 totalpages/hasMore 停止。
        """
        if pages is None:
            pages = _env_int("CNINFO_ANNOUNCEMENT_MAX_PAGES", 100)

        page_size = min(_env_int("CNINFO_ANNOUNCEMENT_PAGE_SIZE", 30), 30)
        news = []
        url  = f"{self.BASE}/new/hisAnnouncement/query"
        window_end = window_end or datetime.now()
        window_start = window_start or window_end
        begin_date = window_start.strftime("%Y-%m-%d")
        end_date = window_end.strftime("%Y-%m-%d")
        seen = set()
        retry_limit = max(1, _env_int("CNINFO_PAGE_RETRY", 3))

        def collect_partition(column: str, plate: str, label: str) -> Dict[str, Any]:
            empty_pages = 0
            total_pages_seen = 0
            pages_fetched = 0
            retries = 0
            stop_reason = "page_cap"
            complete = False
            for page in range(1, pages + 1):
                data = {
                    "pageNum": page, "pageSize": page_size,
                    "column": column, "tabName": "fulltext",
                    "plate": plate, "stock": "", "searchkey": "",
                    "secid": "", "category": "", "trade": "",
                    "seDate": f"{begin_date}~{end_date}",
                    "sortName": "time", "sortType": "desc",
                    "isHLtitle": True,
                }
                payload = None
                for attempt in range(retry_limit):
                    try:
                        resp = self.session.post(url, data=data, timeout=12)
                        payload = resp.json()
                        if isinstance(payload, dict):
                            break
                    except Exception as e:
                        retries += 1
                        if attempt + 1 >= retry_limit:
                            logger.warning("  [巨潮公告 %s p%s] 失败: %s", label, page, e)
                        else:
                            time.sleep(0.3 * (attempt + 1))
                if not isinstance(payload, dict):
                    stop_reason = "request_failed"
                    break
                ann_list = payload.get("announcements", [])
                try:
                    total_pages = int(payload.get("totalpages") or 0)
                except Exception:
                    total_pages = 0
                total_pages_seen = max(total_pages_seen, total_pages)
                has_more = payload.get("hasMore")
                if not ann_list:
                    empty_pages += 1
                    if empty_pages >= 2:
                        stop_reason = "empty_pages"
                        complete = not total_pages_seen or page >= total_pages_seen
                        break
                    time.sleep(0.2)
                    continue
                empty_pages = 0
                pages_fetched += 1
                page_new = 0
                for ann in ann_list:
                    title = str(ann.get("announcementTitle", "")).strip()
                    if not title:
                        continue
                    dedup_key = str(ann.get("announcementId") or "").strip()
                    if not dedup_key:
                        dedup_key = f"{ann.get('secCode','')}:{title}"
                    if dedup_key in seen:
                        continue
                    seen.add(dedup_key)
                    page_new += 1
                    ts = ann.get("announcementTime", 0)
                    try:
                        ptime = datetime.fromtimestamp(int(ts) / 1000).strftime("%Y-%m-%d %H:%M:%S")
                    except Exception:
                        ptime = end_date + " 00:00:00"
                    news.append({
                        "title":    f"【公告】{ann.get('secName','')}({ann.get('secCode','')}): {title}",
                        "content":  title,
                        "pub_time": ptime,
                        "source":   "巨潮公告",
                        "url":      self.BASE + "/new/disclosure/detail?announcementId="
                                    + str(ann.get("announcementId", "")),
                    })
                if page > 1 and page_new == 0:
                    # 巨潮偶尔会把上一页重复返回。重新请求同一页；仍重复才判为不完整，
                    # 后续由沪/深/北分区采集补齐，避免无限循环。
                    recovered = False
                    for attempt in range(1, retry_limit):
                        retries += 1
                        time.sleep(0.3 * attempt)
                        retry_payload = self.session.post(url, data=data, timeout=12).json()
                        retry_items = retry_payload.get("announcements", []) if isinstance(retry_payload, dict) else []
                        retry_new = 0
                        for ann in retry_items:
                            dedup_key = str(ann.get("announcementId") or "").strip()
                            if not dedup_key:
                                dedup_key = f"{ann.get('secCode','')}:{ann.get('announcementTitle','')}"
                            if dedup_key in seen:
                                continue
                            title = str(ann.get("announcementTitle", "")).strip()
                            if not title:
                                continue
                            seen.add(dedup_key)
                            retry_new += 1
                            ts = ann.get("announcementTime", 0)
                            try:
                                ptime = datetime.fromtimestamp(int(ts) / 1000).strftime("%Y-%m-%d %H:%M:%S")
                            except Exception:
                                ptime = end_date + " 00:00:00"
                            news.append({
                                "title": f"【公告】{ann.get('secName','')}({ann.get('secCode','')}): {title}",
                                "content": title,
                                "pub_time": ptime,
                                "source": "巨潮公告",
                                "url": self.BASE + "/new/disclosure/detail?announcementId=" + str(ann.get("announcementId", "")),
                            })
                        if retry_new:
                            recovered = True
                            break
                    if not recovered:
                        stop_reason = "repeated_page"
                        logger.warning(
                            "  [巨潮公告 %s] p%s 重试后仍重复（pageSize=%s，totalpages=%s）",
                            label, page, page_size, total_pages or "未知",
                        )
                        break
                if total_pages and page >= total_pages:
                    stop_reason = "total_pages"
                    complete = True
                    break
                if has_more is False:
                    stop_reason = "has_more_false"
                    complete = True
                    break
                time.sleep(0.15)
            else:
                complete = not total_pages_seen or pages >= total_pages_seen
            return {
                "label": label,
                "column": column,
                "plate": plate,
                "complete": complete,
                "pages_fetched": pages_fetched,
                "pages_expected": total_pages_seen,
                "stop_reason": stop_reason,
                "retries": retries,
            }

        primary = collect_partition("szse", "", "全市场")
        partitions = [primary]
        if not primary["complete"] and os.getenv("CNINFO_SEGMENT_RECOVERY", "1").lower() not in ("0", "false", "no", "off"):
            logger.warning("  [巨潮公告] 全市场分页不完整，改按沪/深/北分区补采")
            partitions.extend([
                collect_partition("szse", "sz", "深市"),
                collect_partition("sse", "sh", "沪市"),
                collect_partition("bse", "bj", "北交所"),
            ])

        recovery = partitions[1:]
        recovered_complete = bool(recovery) and all(p["complete"] for p in recovery)
        complete = primary["complete"] or recovered_complete
        self.last_announcement_meta = {
            "complete": complete,
            "pages_fetched": sum(p["pages_fetched"] for p in partitions),
            "pages_expected": primary["pages_expected"],
            "stop_reason": "partition_recovery" if recovered_complete and not primary["complete"] else primary["stop_reason"],
            "partitions": partitions,
        }
        logger.info(f"  [巨潮公告] 采集 {len(news)} 条")
        if not complete:
            logger.warning("  [巨潮公告] 采集仍不完整: %s", self.last_announcement_meta)
        return news
