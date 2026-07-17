"""股票行业查询：多源级联（akshare→同花顺→新浪），双级缓存 + TTL + 持仓板块兜底。

历史 bug：旧版 _lookup_sector 把所有持仓贴成"最近一条新闻板块"
（filter 里 OR 条件退化为"任何有 sector 的新闻"，频率最高的"金融"被全员复用）。
新方案：
  0. ★ 主源：akshare stock_individual_info_em（最快、最稳，每只 ~0.3s）
  1. 主源：同花顺 basic.10jqka.com.cn 公司资料页（"所属申万行业"）
  2. 备源：新浪 vip.stock.finance.sina.com.cn 所属行业表
  3. 三连失败 → AnalyzedNews 里真正命中 code/name 的最近一条
  4. 再不行 → "其他"

缓存格式升级（2026-05+）：
  v1（旧）: {"600519": "白酒Ⅱ", ...}
  v2（新）: {"600519": {"sector": "白酒Ⅱ", "ts": 1714780800}, ...}
  - 加 30 天 TTL，避免 ST/重组/退市等情况长期错值
  - 读取时自动兼容 v1（没 ts → 视为永久有效，避免一次 pipeline 重跑全量）
"""

from __future__ import annotations

import json
import logging
import os
import re
import time

from sqlalchemy.orm import Session

from app.config import settings
from app.models.analysis import AnalyzedNews
from app.utils.legacy_bridge import init_legacy_path

logger = logging.getLogger(__name__)

_INDUSTRY_CACHE_FILE = os.path.join(settings.LEGACY_DIR, "data", "stock_industry.json")
_INDUSTRY_TTL_SECS         = 30 * 86400   # 主源（akshare HTTPS）：30 天
_INDUSTRY_TTL_LOW_TRUST    = 7  * 86400   # 低信任源（HTTP 兜底）：7 天，强制定期复查

# 来源标识。下游可根据这个字段决定是否降权 / 二次校验
SOURCE_AKSHARE       = "akshare"          # HTTPS、官方接口、最可信
SOURCE_10JQKA_HTTP   = "10jqka_http"      # HTTP 明文 + 反爬限制 → 低信任
SOURCE_SINA_HTTPS    = "sina"             # 已切 HTTPS，中信任
SOURCE_SINA_SUGGEST  = "sina_suggest"     # HTTPS、模糊匹配，中信任
SOURCE_NEWS_FALLBACK = "news_lookup"      # 从 AnalyzedNews 反查，最弱

_LOW_TRUST_SOURCES = {SOURCE_10JQKA_HTTP, SOURCE_NEWS_FALLBACK}
_industry_mem: dict = {}
_industry_loaded = False


def _load_industry_cache():
    global _industry_mem, _industry_loaded
    if _industry_loaded:
        return
    _industry_loaded = True
    try:
        if os.path.exists(_INDUSTRY_CACHE_FILE):
            with open(_INDUSTRY_CACHE_FILE, encoding="utf-8") as f:
                _industry_mem = json.load(f) or {}
    except Exception as e:
        logger.debug(f"[industry] 读取缓存失败: {e}")
        _industry_mem = {}


def _save_industry_cache():
    try:
        os.makedirs(os.path.dirname(_INDUSTRY_CACHE_FILE), exist_ok=True)
        tmp = _INDUSTRY_CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_industry_mem, f, ensure_ascii=False)
        os.replace(tmp, _INDUSTRY_CACHE_FILE)
    except Exception as e:
        logger.debug(f"[industry] 保存缓存失败: {e}")


def _cache_lookup(code: str) -> str:
    """读缓存：兼容 v1/v2/v3 三档格式，返回 sector 或空串。

    v1: 字符串值（老数据，永久有效，避免首次升级全量重查）
    v2: {sector, ts}（30 天 TTL）
    v3: {sector, ts, source}（按 source 决定 TTL：低信任源 7 天）
    """
    if not code:
        return ""
    val = _industry_mem.get(code)
    if val is None:
        return ""
    if isinstance(val, str):
        return val  # v1 老数据
    if isinstance(val, dict):
        sector = val.get("sector") or ""
        ts     = val.get("ts") or 0
        source = val.get("source") or ""
        if not sector:
            return ""
        ttl = _INDUSTRY_TTL_LOW_TRUST if source in _LOW_TRUST_SOURCES else _INDUSTRY_TTL_SECS
        if ts and time.time() - ts > ttl:
            return ""  # 过期视为未命中
        return sector
    return ""


def _cache_lookup_full(code: str) -> dict:
    """读缓存——返回完整 dict（含 source/ts），供下游决定是否降权或二次校验。
    未命中或过期返回 {}。"""
    if not code:
        return {}
    val = _industry_mem.get(code)
    if val is None:
        return {}
    if isinstance(val, str):
        return {"sector": val, "ts": 0, "source": "legacy_v1"}
    if isinstance(val, dict):
        # 不返回过期项
        sector = val.get("sector") or ""
        ts     = val.get("ts") or 0
        source = val.get("source") or ""
        if not sector:
            return {}
        ttl = _INDUSTRY_TTL_LOW_TRUST if source in _LOW_TRUST_SOURCES else _INDUSTRY_TTL_SECS
        if ts and time.time() - ts > ttl:
            return {}
        return {"sector": sector, "ts": ts, "source": source, "trusted": source not in _LOW_TRUST_SOURCES}
    return {}


def _cache_set(code: str, sector: str, source: str = SOURCE_AKSHARE):
    """写缓存——必须带 source。低信任源（HTTP/News 兜底）会用更短 TTL。
    迁移期：老调用方不传 source 时默认 akshare（兼容）。"""
    if not code or not sector:
        return
    _industry_mem[code] = {
        "sector": sector,
        "ts":     int(time.time()),
        "source": source,
    }


def _fetch_industry_akshare(code: str) -> tuple:
    """通过 akshare stock_individual_info_em 拿"行业"字段。
    返回 (sector, error_str)。比同花顺/新浪的 HTML 解析快得多、更稳。"""
    if not code:
        return "", "空代码"
    if str(os.getenv("INDUSTRY_AKSHARE_ENABLED", "")).strip().lower() not in {"1", "true", "yes", "on"}:
        return "", "akshare 行业源未启用"
    try:
        init_legacy_path()
        import akshare as ak
        from utils.no_proxy_http import no_proxy_call
        df = no_proxy_call(ak.stock_individual_info_em, symbol=code)
        if df is None or df.empty:
            return "", "akshare empty"
        # 期望结构：item / value 两列，"行业"行
        for _, row in df.iterrows():
            item = str(row.get("item", "")).strip()
            if item == "行业":
                v = str(row.get("value", "")).strip()
                v = _clean_industry_value(v)
                if v:
                    return v, ""
        return "", "akshare 无行业字段"
    except Exception as e:
        return "", f"akshare {type(e).__name__}: {e}"


def _sina_prefix(code: str) -> str:
    """新浪代码前缀：沪市 sh，深市/创业板 sz，北交所 bj。"""
    c = str(code).strip()
    if c.startswith(("60", "68", "9", "11", "13", "5")):
        return "sh"
    if c.startswith(("4", "8")):
        return "bj"
    return "sz"


def _no_proxy_session():
    """无代理 requests.Session，复用 legacy/utils/no_proxy_http.py。"""
    init_legacy_path()
    from utils.no_proxy_http import no_proxy_session as _impl
    return _impl()


def _decode_response(r) -> str:
    """同花顺/新浪页面可能是 GBK，做兜底解码。"""
    init_legacy_path()
    from utils.no_proxy_http import decode_response as _impl
    return _impl(r)


def _clean_industry_value(val: str) -> str:
    """归一化行业名：去罗马数字后缀/空白/特殊字符。"""
    if not val:
        return ""
    v = val.strip().replace("\xa0", " ").replace("　", " ")
    v = v.replace("—", "-").replace("–", "-")
    v = re.sub(r"[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩⅪⅫI1234]+$", "", v).strip()
    return v


def _fetch_industry_10jqka(code: str) -> tuple:
    """同花顺公司资料页（HTML），优先取破折号后的细分行业名。

    注意（P2-4）：实测同花顺的 HTTPS 端点会返回 403（反爬把 https 直接挡了），
    只能保留 HTTP。akshare（HTTPS 默认）已经是行业查询的主源（_get_stock_industry
    优先调它），同花顺仅作兜底。结果落库时不区分来源，但日志里会标记低信任。
    """
    url = f"http://basic.10jqka.com.cn/{code}/company.html"
    try:
        sess = _no_proxy_session()
        r = sess.get(url, timeout=8)
        if r.status_code != 200:
            return "", f"10jqka HTTP {r.status_code}"
        html = _decode_response(r)
        patterns = [
            r"所属申万行业[：:]\s*</strong>\s*<span[^>]*>([^<]+)</span>",
            r"所属中证行业[：:]\s*</strong>\s*<span[^>]*>([^<]+)</span>",
            r"所属证监会行业[：:]\s*</strong>\s*<span[^>]*>([^<]+)</span>",
            r"所属[^<：:]{0,6}行业[：:]\s*</strong>\s*<span[^>]*>([^<]+)</span>",
        ]
        for pat in patterns:
            m = re.search(pat, html)
            if not m:
                continue
            raw = m.group(1).strip()
            if not raw or raw in ("-", "--", "—"):
                continue
            if "—" in raw or "-" in raw or "–" in raw:
                parts = re.split(r"\s*[—\-–]\s*", raw, maxsplit=1)
                val = _clean_industry_value(parts[-1] if parts[-1] else parts[0])
            else:
                val = _clean_industry_value(raw)
            if val:
                # P2-4：同花顺走 HTTP，标记低信任源；上游可借此交叉验证
                logger.info(f"[industry] {code} 行业取自 10jqka [低信任源/HTTP明文]: {val}")
                return val, ""
        return "", "10jqka 页面无行业字段"
    except Exception as e:
        return "", f"10jqka {type(e).__name__}: {str(e)[:100]}"


def _fetch_industry_sina(code: str) -> tuple:
    """新浪所属行业页。"""
    url = (
        "https://vip.stock.finance.sina.com.cn/corp/go.php/"
        f"vCI_CorpOtherInfo/stockid/{code}/menu_num/2.phtml"
    )
    try:
        sess = _no_proxy_session()
        r = sess.get(url, timeout=8)
        if r.status_code != 200:
            return "", f"sina HTTP {r.status_code}"
        html = _decode_response(r)
        m = re.search(
            r"所属行业板块.*?同行业个股.*?<td[^>]*>([^<]+)</td>",
            html, re.S,
        )
        if m:
            val = _clean_industry_value(m.group(1))
            if val and val not in ("-", "--"):
                return val, ""
        return "", "sina 页面无所属行业"
    except Exception as e:
        return "", f"sina {type(e).__name__}: {str(e)[:100]}"


def _fetch_industry_sina_suggest(code: str) -> tuple:
    """新浪 suggest 接口（仅作存活性确认，不提供行业字段）。"""
    url = f"https://suggest3.sinajs.cn/suggest/type=&key={code}"
    try:
        sess = _no_proxy_session()
        sess.headers["Referer"] = "https://finance.sina.com.cn"
        r = sess.get(url, timeout=5)
        if r.status_code != 200:
            return "", f"sina-suggest HTTP {r.status_code}"
        _decode_response(r)
        return "", "sina-suggest 不提供行业字段"
    except Exception as e:
        return "", f"sina-suggest {type(e).__name__}: {str(e)[:100]}"


def _fetch_industry_from_akshare(code: str, retries: int = 2) -> tuple:
    """多源级联（同花顺 → 新浪）。
    返回 (sector, error_str)；这里不带 source，由调用方根据具体路径推断；
    更精确的版本见 _fetch_with_source。"""
    sector, source, err = _fetch_with_source_fallback(code)
    return sector, err


def _fetch_with_source_fallback(code: str) -> tuple:
    """级联兜底拉行业：(sector, source, error)。便于 caller 写缓存时记下 source。"""
    errs: list = []

    ind, err = _fetch_industry_10jqka(code)
    if ind:
        return ind, SOURCE_10JQKA_HTTP, ""    # HTTP 明文 → 低信任
    errs.append(err or "10jqka 空")
    logger.debug(f"[industry] 10jqka 查 {code} 失败: {errs[-1]}")

    ind, err = _fetch_industry_sina(code)
    if ind:
        return ind, SOURCE_SINA_HTTPS, ""     # 已切 HTTPS → 中信任
    errs.append(err or "sina 空")

    ind, err = _fetch_industry_sina_suggest(code)
    if ind:
        return ind, SOURCE_SINA_SUGGEST, ""
    errs.append(err or "sina_suggest 空")

    logger.warning(f"[industry] 兜底源全部失败 code={code}: {' | '.join(errs)}")
    return "", "", " | ".join(errs)


def _get_stock_industry(code: str) -> str:
    """拿一个 code 的真实行业，带双级缓存。未知返回空串。

    缓存 TTL 按 source 分档：
      akshare/sina HTTPS：30 天
      10jqka HTTP / news fallback：7 天（强制定期复查）
    """
    if not code:
        return ""
    _load_industry_cache()
    cached = _cache_lookup(code)
    if cached:
        return cached
    # 优先级：akshare → 同花顺/新浪 兜底
    ind, _ = _fetch_industry_akshare(code)
    source = SOURCE_AKSHARE if ind else None
    if not ind:
        ind, source, _ = _fetch_with_source_fallback(code)
    if ind:
        _cache_set(code, ind, source=source or SOURCE_AKSHARE)
        _save_industry_cache()
    return ind


def _get_stock_industry_with_reason(code: str) -> tuple:
    """同 _get_stock_industry，但同时返回失败原因（refresh 端点诊断用）。"""
    if not code:
        return "", "空代码"
    _load_industry_cache()
    cached = _cache_lookup(code)
    if cached:
        return cached, ""
    ind, err = _fetch_industry_akshare(code)
    if ind:
        _cache_set(code, ind, source=SOURCE_AKSHARE)
        _save_industry_cache()
        return ind, ""
    # 兜底走老的级联（带 source 信息）
    ind2, source2, err2 = _fetch_with_source_fallback(code)
    if ind2:
        _cache_set(code, ind2, source=source2)
        _save_industry_cache()
        return ind2, ""
    return "", f"{err} | {err2}"


def _prefetch_industries_batch(codes: list, sleep_secs: float = 0.15) -> int:
    """
    pipeline 启动时一次性把可疑持仓的行业批量预热到缓存。
    虽然 akshare 只支持单只查询，但顺序串行 + 短 sleep 比"一只可疑持仓查一次外部页面"
    显著更快（akshare 0.3s/只 vs 同花顺 HTML 3-5s/只），且单次 pipeline 内不重复查询。

    Args:
        codes: 待预热的代码列表
        sleep_secs: 每只之间的 sleep（避免限频，默认 0.15s）
    Returns: 实际查询成功的条数
    """
    if not codes:
        return 0
    _load_industry_cache()
    miss = [c for c in codes if not _cache_lookup(c)]
    if not miss:
        return 0
    ok = 0
    for c in miss:
        ind, _ = _fetch_industry_akshare(c)
        if ind:
            _cache_set(c, ind)
            ok += 1
        if sleep_secs > 0:
            time.sleep(sleep_secs)
    if ok:
        _save_industry_cache()
    logger.info(f"[industry] 批量预热: 待查 {len(miss)} 只 / 成功 {ok} 只")
    return ok


def _lookup_sector(db: Session, code: str, name: str) -> str:
    """获取股票归属板块：akshare 行业优先，失败再从真正命中的新闻取。"""
    ind = _get_stock_industry(code)
    if ind:
        return ind

    if code or name:
        try:
            cond = None
            if code:
                cond = AnalyzedNews.title.contains(code)
            if name:
                name_cond = AnalyzedNews.title.contains(name)
                cond = name_cond if cond is None else (cond | name_cond)
            news = (
                db.query(AnalyzedNews)
                  .filter(cond)
                  .filter(AnalyzedNews.sector.isnot(None))
                  .filter(AnalyzedNews.sector != "")
                  .order_by(AnalyzedNews.id.desc())
                  .first()
            )
            if news and news.sector:
                return news.sector
        except Exception:
            pass

    return "其他"


def _is_suspicious_sector(val: str) -> bool:
    """
    判定一个 sector 值是不是"历史脏数据"。

    典型脏值：空串 / "其他" / "金融" / "金融业" / "金融服务" / "银行/金融"
    （真实 akshare 值是细类如"股份制银行II"/"保险II"/"证券II" 等）。
    """
    if not val:
        return True
    s = str(val).strip()
    if s in ("其他", "金融", "金融业", "金融服务", "银行/金融"):
        return True
    if s == "金融" or "/金融" in s or s.endswith("金融"):
        return True
    return False
