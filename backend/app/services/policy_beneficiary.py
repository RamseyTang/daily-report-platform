"""Policy-class news → beneficiary sector suggestions (reporting / attribution).

Small transparent keyword map. Used by manual_ai dump/check/preopen to suggest
受益板块 for capital-market support tools. Does NOT change entry/exit or regime
logic by default.

Config flag (system_config):
  news.policy_beneficiary_affects_selection = off|on
    off (default): beneficiary sectors are stored for reporting/observation only
                   (scoring_metadata_json.beneficiary_sectors + dump hints).
                   They are NOT merged into AnalyzedNews.sector for Phase B /
                   research ranking matching.
    on: also append beneficiaries into the persisted sector string so sector-level
        aggregates (dashboard / research sidecar) count 券商 etc. Still does not
        change strategy parameters, MA rules, or regime logic.

Map keys are substrings matched against title+brief (case-sensitive Chinese).
"""
from __future__ import annotations

import re
from typing import Dict, List, Sequence, Tuple

# (pattern, beneficiary sectors). First match wins per pattern; results are unioned.
POLICY_BENEFICIARY_MAP: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("互换便利", ("券商", "证券", "非银金融", "保险")),
    ("SFISF", ("券商", "证券", "非银金融", "保险")),
    ("回购增持再贷款", ("券商", "证券", "非银金融")),
    ("回购增持专项贷款", ("券商", "证券", "非银金融")),
    ("股票回购增持再贷款", ("券商", "证券", "非银金融")),
    ("增持再贷款", ("券商", "证券", "非银金融")),
    ("专项贷款", ("券商", "证券", "非银金融")),
    ("平准基金", ("券商", "证券", "非银金融", "保险")),
    ("汇金增持", ("券商", "证券", "非银金融", "保险")),
    ("稳市", ("券商", "证券", "非银金融")),
    ("稳定市场", ("券商", "证券", "非银金融")),
    ("资本市场工具", ("券商", "证券", "非银金融", "保险")),
    ("支持资本市场", ("券商", "证券", "非银金融", "保险")),
    ("资本市场改革", ("券商", "证券", "非银金融", "金融科技")),
    ("印花税", ("券商", "证券", "非银金融")),
    ("两融", ("券商", "证券", "非银金融")),
    ("融资融券", ("券商", "证券", "非银金融")),
    ("央行、证监会", ("券商", "证券", "非银金融", "保险")),
    ("央行证监会", ("券商", "证券", "非银金融", "保险")),
    ("座谈会", ("券商", "证券", "非银金融")),  # only counted when also capital-market context below
)

# 座谈会 alone is too broad; require a capital-market co-signal.
_SYMPOSIUM_NEEDS = re.compile(
    r"资本市场|证监|央行|证券|基金|保险|互换便利|再贷款|稳市|平准|汇金|两融|印花税"
)

# Default reporting-only flag key
AFFECTS_SELECTION_KEY = "news.policy_beneficiary_affects_selection"


def suggest_beneficiary_sectors(title: str, brief: str = "") -> List[str]:
    """Return ordered unique beneficiary sectors for a policy-class headline."""
    text = f"{title or ''} {brief or ''}"
    if not text.strip():
        return []
    out: List[str] = []
    seen = set()
    for pat, sectors in POLICY_BENEFICIARY_MAP:
        if pat not in text:
            continue
        if pat == "座谈会" and not _SYMPOSIUM_NEEDS.search(text):
            continue
        for s in sectors:
            if s not in seen:
                seen.add(s)
                out.append(s)
    return out


def enrich_dump_news_row(row: dict) -> dict:
    """Add optional `bsec` hint on lean dump rows when policy keywords hit."""
    if not isinstance(row, dict):
        return row
    title = str(row.get("t") or row.get("title") or "")
    brief = str(row.get("c") or row.get("brief") or row.get("b") or "")
    hits = str(row.get("k") or "")
    # Only annotate policy-class or capital-market keyword hits
    bsec = suggest_beneficiary_sectors(title, brief)
    if bsec and ("policy" in hits or bsec):
        row = dict(row)
        row["bsec"] = bsec
    return row


def beneficiary_affects_selection(db=None) -> bool:
    """True only when explicitly enabled; default False (reporting only)."""
    if db is None:
        return False
    try:
        from app.services.config_service import get_config
        v = get_config(db, AFFECTS_SELECTION_KEY)
        return str(v or "").strip().lower() in {"1", "true", "yes", "on"}
    except Exception:
        return False


def merge_sector_for_persist(primary_sector: str, beneficiaries: Sequence[str], *, affects_selection: bool) -> str:
    """How sector is written to AnalyzedNews.sector.

    Reporting-only: keep primary (e.g. 政策). Selection-on: append beneficiaries.
    """
    primary = (primary_sector or "").strip()
    bens = [s for s in beneficiaries or [] if s and s != primary]
    if not affects_selection or not bens:
        return primary
    parts = [primary] if primary else []
    for s in bens:
        if s not in parts:
            parts.append(s)
    return "/".join(parts)[:30]  # AnalyzedNews.sector String(30)


def extract_beneficiaries_from_item(item: dict) -> List[str]:
    """Read beneficiaries from compact output fields secs/bsec or full keys."""
    if not isinstance(item, dict):
        return []
    raw = item.get("bsec") or item.get("secs") or item.get("beneficiary_sectors")
    if raw is None:
        # fall back to keyword suggestion from brief/title if scorer left sec=政策
        return []
    if isinstance(raw, str):
        parts = re.split(r"[/,;|、，\s]+", raw)
        return [p for p in parts if p]
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw if str(x).strip()]
    return []
