"""
stock_universe.py
全量A股行情数据采集器
行情快照数据源优先级（任一成功即返回，不再继续）：
  1. 本地缓存（2小时内有效）
  2. 新浪财经 HTTP 直连（主力，完全绕过东方财富，系统代理下也稳定）
  3. 腾讯证券 HTTP 直连（兜底）
  4. AData 实时行情（可选兜底，当前网络下可能返回空）
  5. AkShare stock_zh_a_spot_em（东方财富全量，用 no_proxy_call 包一层，仍可能被境外代理阻断）
  6. AkShare 沪/深/北 分市采集（最后兜底）

所有对外 HTTP / akshare 调用都经过 legacy/utils/no_proxy_http.py 的
no_proxy_session() / no_proxy_call()，规避 macOS 系统代理 + Clash/V2Ray 环境变量。
"""

import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional

# ── C1：进程内 snapshot 单例缓存 ────────────────────────────────
# 多个 service（pipeline_service、stock_analysis_service、snapshots refresh
# 等）每次都 `StockUniverse().get_market_snapshot(use_cache=True)`，
# 虽然有 JSON 文件缓存，但反序列化 + 实例化每次都跑一遍。
# 这里加一层 30 分钟内存 TTL，让所有调用共享同一个 dict 引用。
_SNAPSHOT_MEM_LOCK = threading.Lock()
_SNAPSHOT_MEM_TTL  = 1800   # 30 分钟（行情数据 30 分钟内不会显著变化）

# P2-2 修复：拆 data_ts vs loaded_ts
#   data_ts:   真实采集时间（actual quote time）
#               文件命中时取 file mtime，远端拉取时取 time.time()
#   loaded_ts: 装入内存时间（缓存命中判断用）
#               每次 hit 文件或内存复用都更新
# 旧 ts 字段保留作 alias=data_ts 以做向后兼容
_SNAPSHOT_MEM      = {"data_ts": 0.0, "loaded_ts": 0.0, "data": None, "key": ""}


def get_snapshot_freshness() -> dict:
    """返回当前 snapshot 缓存层的新鲜度信息（P2-1/P2-2 用于实盘页时效标签）。

    age_seconds **永远以 data_ts 为基准**——回答"这份行情几分钟前采集的"，
    而不是"几分钟前装到内存的"（区别：盘后启动直接读 1.5 小时前的文件，
    旧版会标"刚刚"，新版正确标"90 分钟前"）。
    """
    with _SNAPSHOT_MEM_LOCK:
        mem = _SNAPSHOT_MEM
        if not mem.get("data"):
            return {
                "has_data": False, "age_seconds": -1,
                "data_ts": 0, "loaded_ts": 0,
                "ts": 0,   # 兼容老字段
                "ttl": _SNAPSHOT_MEM_TTL,
            }
        data_ts   = mem.get("data_ts") or 0
        loaded_ts = mem.get("loaded_ts") or data_ts
        return {
            "has_data":   True,
            "age_seconds": int(time.time() - data_ts) if data_ts else -1,
            "data_ts":    data_ts,
            "loaded_ts":  loaded_ts,
            "ts":         data_ts,   # 兼容老调用方
            "ttl":        _SNAPSHOT_MEM_TTL,
        }

# 允许从 legacy 根目录 import utils.*
_LEGACY_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _LEGACY_ROOT not in sys.path:
    sys.path.insert(0, _LEGACY_ROOT)
from utils.no_proxy_http import no_proxy_session, no_proxy_call  # noqa: E402

logger = logging.getLogger(__name__)

DATA_DIR  = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")


# P1-2 修复：原版 TODAY_STR/TODAY_NUM 在模块导入时一次计算，进程跨午夜后
# 文件缓存名 / 内存 key / 历史价缓存全部还指向昨天，导致跨天后还在读旧数据。
# 改成函数动态获取，cache_file/mem_key/hist 三个引用点都用函数。
def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _today_num() -> str:
    return datetime.now().strftime("%Y%m%d")


# 旧别名仅供向后兼容外部 import；运行时不要再读这俩
TODAY_STR = _today_str()
TODAY_NUM = _today_num()

os.makedirs(DATA_DIR, exist_ok=True)

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}


class StockUniverse:

    # ──────────────────────────────────────────────────────────
    # 全量股票列表
    # ──────────────────────────────────────────────────────────
    def get_all_stocks(self, use_cache: bool = True) -> List[Dict]:
        cache_file = os.path.join(DATA_DIR, f"stocks_{_today_num()}.json")
        if use_cache and os.path.exists(cache_file):
            with open(cache_file, encoding="utf-8") as f:
                stocks = json.load(f)
            logger.info(f"  [股票列表] 缓存 {len(stocks)} 只")
            return stocks

        from collectors.cninfo_collector import CninfoCollector
        stocks = CninfoCollector().get_all_stocks(exclude_st=True)
        if not stocks:
            stocks = self._get_stocks_akshare()

        if stocks:
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(stocks, f, ensure_ascii=False)
        return stocks

    def _get_stocks_akshare(self) -> List[Dict]:
        try:
            import akshare as ak
            df = no_proxy_call(ak.stock_info_a_code_name)
            if df is None or df.empty:
                return []
            stocks = []
            for _, row in df.iterrows():
                code = str(row.get("code", row.get("股票代码", ""))).strip()
                name = str(row.get("name", row.get("股票名称", ""))).strip()
                if not code or not name:
                    continue
                if "ST" in name.upper() or "退" in name:
                    continue
                stocks.append({"code": code, "name": name,
                                "market": "A股", "industry": "", "org_id": ""})
            logger.info(f"  [AkShare备用] {len(stocks)} 只")
            return stocks
        except Exception as e:
            logger.warning(f"  AkShare股票列表失败: {e}")
            return []

    # ──────────────────────────────────────────────────────────
    # 全量当日行情快照（多源降级）
    # ──────────────────────────────────────────────────────────
    def get_market_snapshot(self, use_cache: bool = True) -> Dict[str, Dict]:
        """
        返回全量A股当日行情快照，key=股票代码
        每条含：name, price, change_pct, volume, turnover, mkt_cap, pe, pb, high_52w, low_52w

        缓存层级（命中即返回）：
          1. 进程内内存缓存（30 分钟 TTL，跨多个 StockUniverse 实例共享）
          2. 当日 JSON 文件缓存（2 小时 TTL）
          3. 远端拉取（4 个数据源依次降级）
        use_cache=False 时跳过 1 和 2，强制远端拉取。
        """
        today_num  = _today_num()  # P1-2：跨天动态求值
        cache_file = os.path.join(DATA_DIR, f"snapshot_{today_num}.json")
        mem_key    = today_num   # 跨日期不应共享

        # 1. 进程内内存（C1）
        # P2-2：loaded_ts 控制 30min TTL（"装内存多久了"）；
        # data_ts 是真实采集时间，用于 freshness 标签。
        if use_cache:
            with _SNAPSHOT_MEM_LOCK:
                mem = _SNAPSHOT_MEM
                loaded_ts = mem.get("loaded_ts") or 0
                if (mem["data"] is not None
                        and mem["key"] == mem_key
                        and time.time() - loaded_ts < _SNAPSHOT_MEM_TTL):
                    logger.info(f"  [行情快照] 内存命中，{len(mem['data'])} 只")
                    return mem["data"]

            # 2. 文件缓存（2 小时）
            if os.path.exists(cache_file):
                file_mtime = os.path.getmtime(cache_file)
                age = time.time() - file_mtime
                if age < 7200:
                    with open(cache_file, encoding="utf-8") as f:
                        data = json.load(f)
                    logger.info(f"  [行情快照] 文件命中，{len(data)} 只 ({int(age)}s 前采集)")
                    # P2-2：data_ts 用文件 mtime（真实采集时间，可能 1 小时前），
                    # loaded_ts 用 now（用于 30min 内存 TTL 判断）。
                    # 老版本两个字段都用 now，导致 90 分钟前的行情显示成"刚刚"。
                    with _SNAPSHOT_MEM_LOCK:
                        _SNAPSHOT_MEM.update(
                            data=data, key=mem_key,
                            data_ts=file_mtime,
                            loaded_ts=time.time(),
                        )
                    return data

        snapshot: Dict[str, Dict] = {}

        # 新浪/腾讯优先，东方财富兜底（EM 易被代理阻断）
        sources = [
            ("新浪财经",       self._snapshot_from_sina),
            ("腾讯证券",       self._snapshot_from_tencent),
            ("AData",          self._snapshot_from_adata),
            ("东方财富全量",   self._snapshot_from_em_all),
            ("东方财富分市",   self._snapshot_from_em_split),
        ]

        for label, func in sources:
            if snapshot:
                break
            logger.info(f"  [行情快照] 尝试数据源: {label}...")
            try:
                snapshot = func()
            except Exception as e:
                logger.warning(f"  [行情快照-{label}] 异常: {e}")

        if snapshot:
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False)
            logger.info(f"  [行情快照] 最终获取 {len(snapshot)} 只")
            # P2-2：远端真实拉取的——data_ts 和 loaded_ts 都是 now（同时刻）
            with _SNAPSHOT_MEM_LOCK:
                now_ts = time.time()
                _SNAPSHOT_MEM.update(
                    data=snapshot, key=mem_key,
                    data_ts=now_ts, loaded_ts=now_ts,
                )
        else:
            logger.warning("  [行情快照] 所有数据源均失败，返回空快照")
        return snapshot

    # ── 数据源1：东方财富全量（EM，走 no_proxy_call 包一层） ──
    def _snapshot_from_em_all(self) -> Dict[str, Dict]:
        import akshare as ak
        df = no_proxy_call(ak.stock_zh_a_spot_em)
        if df is None or df.empty:
            return {}
        return self._parse_em_df(df, "EM全量")

    # ── 数据源2：东方财富沪深北分开采集 ──────────────────────
    def _snapshot_from_em_split(self) -> Dict[str, Dict]:
        import akshare as ak
        snapshot = {}
        for func_name, label in [
            ("stock_sh_a_spot_em", "EM沪市"),
            ("stock_sz_a_spot_em", "EM深市"),
            ("stock_bj_a_spot_em", "EM北交所"),
        ]:
            func = getattr(ak, func_name, None)
            if func is None:
                continue
            try:
                df = no_proxy_call(func)
                if df is not None and not df.empty:
                    snapshot.update(self._parse_em_df(df, label))
                time.sleep(0.5)
            except Exception as e:
                logger.debug(f"  [{label}] 失败: {e}")
        return snapshot

    # ── 数据源3：新浪财经 HTTP 直连 ───────────────────────────
    def _snapshot_from_sina(self) -> Dict[str, Dict]:
        session = no_proxy_session()
        snapshot = {}
        for market_node in ("sh_a", "sz_a"):
            page = 1
            while True:
                try:
                    url = (
                        "https://vip.stock.finance.sina.com.cn"
                        "/quotes_service/api/json_v2.php"
                        "/Market_Center.getHQNodeData"
                        f"?page={page}&num=100&sort=symbol&asc=1"
                        f"&node={market_node}&symbol=&_s_r_a=init"
                    )
                    resp  = session.get(url, headers=_HEADERS, timeout=10)
                    items = resp.json()
                    if not items:
                        break
                    for it in items:
                        raw_sym = str(it.get("symbol", ""))
                        code = raw_sym.replace("sh", "").replace("sz", "").strip()
                        name = str(it.get("name", "")).strip()
                        if not code or not name or "ST" in name.upper():
                            continue
                        snapshot[code] = {
                            "name":       name,
                            "price":      self._f(it.get("trade")),
                            "change_pct": self._f(it.get("changepercent")),
                            "volume":     self._f(it.get("volume")),
                            "turnover":   self._f(it.get("turnoverratio")),
                            "mkt_cap":    self._f(it.get("mktcap")),
                            "pe":         self._f(it.get("per")),
                            "pb":         self._f(it.get("pb")),
                            "high_52w":   self._f(it.get("high")),
                            "low_52w":    self._f(it.get("low")),
                        }
                    if len(items) < 100:
                        break
                    page += 1
                    time.sleep(0.3)
                except Exception as e:
                    logger.debug(f"  [新浪-{market_node} p{page}] 失败: {e}")
                    break
        if snapshot:
            logger.info(f"  [快照-新浪] {len(snapshot)} 只")
        return snapshot

    # ── 数据源4：腾讯证券 HTTP 直连 ───────────────────────────
    def _snapshot_from_tencent(self) -> Dict[str, Dict]:
        session = no_proxy_session()
        snapshot = {}
        stocks = self.get_all_stocks(use_cache=True)
        if not stocks:
            return {}

        batch_size = 200
        limit      = min(len(stocks), 3000)

        for i in range(0, limit, batch_size):
            batch = stocks[i: i + batch_size]
            codes = []
            for s in batch:
                c      = s["code"]
                prefix = "sh" if c.startswith(("6", "9")) else "sz"
                codes.append(f"{prefix}{c}")
            try:
                url  = f"https://qt.gtimg.cn/q={','.join(codes)}"
                resp = session.get(url, headers=_HEADERS, timeout=10)
                # 格式: v_sh600000="1~浦发银行~600000~10.20~...";
                for line in resp.text.split(";"):
                    m = re.search(r'v_\w+="(.*?)"', line)
                    if not m:
                        continue
                    fields = m.group(1).split("~")
                    if len(fields) < 33:
                        continue
                    code  = fields[2].strip()
                    name  = fields[1].strip()
                    price = self._f(fields[3])
                    if not code or not name or not price or "ST" in name.upper():
                        continue
                    snapshot[code] = {
                        "name":       name,
                        "price":      price,
                        "change_pct": self._f(fields[32]),
                        "volume":     self._f(fields[6]),
                        "turnover":   self._f(fields[38]) if len(fields) > 38 else 0.0,
                        "mkt_cap":    self._f(fields[45]) if len(fields) > 45 else 0.0,
                        "pe":         0.0,
                        "pb":         0.0,
                        "high_52w":   self._f(fields[41]) if len(fields) > 41 else 0.0,
                        "low_52w":    self._f(fields[42]) if len(fields) > 42 else 0.0,
                    }
                time.sleep(0.3)
            except Exception as e:
                logger.debug(f"  [腾讯 batch {i//batch_size+1}] 失败: {e}")

        if snapshot:
            logger.info(f"  [快照-腾讯] {len(snapshot)} 只")
        return snapshot

    # ── 数据源5：AData 实时行情（可选兜底）─────────────────────────
    def _snapshot_from_adata(self) -> Dict[str, Dict]:
        """AData 实时行情。

        AData 的实时接口需要显式传 code_list；部分网络环境下会返回空表。
        因此这里只作为兜底源：能解析多少返回多少，空表不影响后续数据源。
        """
        try:
            import adata
        except Exception as e:
            logger.debug(f"  [快照-AData] 未安装或导入失败: {e}")
            return {}

        stocks = self.get_all_stocks(use_cache=True)
        if not stocks:
            return {}

        stock_names = {str(s.get("code", "")).strip(): str(s.get("name", "")).strip()
                       for s in stocks}
        snapshot: Dict[str, Dict] = {}
        batch_size = 200
        limit = min(len(stocks), 3000)

        for i in range(0, limit, batch_size):
            batch_codes = [
                str(s.get("code", "")).strip()
                for s in stocks[i: i + batch_size]
                if str(s.get("code", "")).strip()
            ]
            if not batch_codes:
                continue
            try:
                df = adata.stock.market.list_market_current(code_list=batch_codes)
                if df is None or getattr(df, "empty", True):
                    continue
                snapshot.update(self._parse_adata_snapshot_df(df, stock_names))
                time.sleep(0.3)
            except Exception as e:
                logger.debug(f"  [AData batch {i//batch_size+1}] 失败: {e}")

        if snapshot:
            # get_market_snapshot 的降级策略是“任一数据源非空即停止”；
            # AData 作为兜底源时，不能让少量局部结果截断后续东方财富兜底。
            min_expected = min(1000, max(1, int(limit * 0.5)))
            if len(snapshot) < min_expected:
                logger.warning(
                    f"  [快照-AData] 仅解析 {len(snapshot)} 只，低于全量阈值 {min_expected}，继续后续兜底"
                )
                return {}
            logger.info(f"  [快照-AData] {len(snapshot)} 只")
        return snapshot

    def _parse_adata_snapshot_df(self, df, stock_names: Optional[Dict[str, str]] = None) -> Dict[str, Dict]:
        stock_names = stock_names or {}
        snapshot: Dict[str, Dict] = {}
        for _, row in df.iterrows():
            code = self._normalize_code(row.get("stock_code", row.get("code", row.get("代码", ""))))
            name = str(row.get("short_name", row.get("name", row.get("名称", "")))).strip()
            if not name:
                name = stock_names.get(code, "")
            price = self._f(row.get("price", row.get("最新价", row.get("close"))))
            if not code or not name or not price or "ST" in name.upper():
                continue
            snapshot[code] = {
                "name":       name,
                "price":      price,
                "change_pct": self._f(row.get("change_pct", row.get("涨跌幅"))),
                "volume":     self._f(row.get("volume", row.get("成交量"))),
                "turnover":   self._f(row.get("turnover_ratio", row.get("换手率"))),
                "mkt_cap":    self._f(row.get("market_cap", row.get("总市值"))),
                "pe":         self._f(row.get("pe", row.get("市盈率"))),
                "pb":         self._f(row.get("pb", row.get("市净率"))),
                "high_52w":   self._f(row.get("high_52w", row.get("52周最高"))),
                "low_52w":    self._f(row.get("low_52w", row.get("52周最低"))),
            }
        return snapshot

    # ── 解析东方财富 DataFrame ─────────────────────────────────
    def _parse_em_df(self, df, label: str) -> Dict[str, Dict]:
        snapshot = {}
        for _, row in df.iterrows():
            code = str(row.get("代码", row.get("CODE", ""))).strip()
            name = str(row.get("名称", row.get("NAME", ""))).strip()
            if not code or not name or "ST" in name.upper():
                continue
            snapshot[code] = {
                "name":       name,
                "price":      self._f(row.get("最新价",    row.get("PRICE"))),
                "change_pct": self._f(row.get("涨跌幅",    row.get("CHANGE_RATE"))),
                "volume":     self._f(row.get("成交量",    row.get("VOLUME"))),
                "turnover":   self._f(row.get("换手率",    row.get("TURNOVERRATE"))),
                "mkt_cap":    self._f(row.get("总市值",    row.get("TOTAL_MARKET_CAP"))),
                "pe":         self._f(row.get("市盈率-动态", row.get("PE_DYNAMIC"))),
                "pb":         self._f(row.get("市净率",    row.get("PB"))),
                "high_52w":   self._f(row.get("52周最高",  row.get("HIGH52W"))),
                "low_52w":    self._f(row.get("52周最低",  row.get("LOW52W"))),
            }
        if snapshot:
            logger.info(f"  [快照-{label}] 解析 {len(snapshot)} 只")
        return snapshot

    # ──────────────────────────────────────────────────────────
    # 个股历史价格
    # ──────────────────────────────────────────────────────────
    def get_price_history(self, code: str, days: int = 90,
                          use_cache: bool = True) -> List[Dict]:
        cache_file = os.path.join(DATA_DIR, f"hist_{code}_{_today_num()}.json")
        if use_cache and os.path.exists(cache_file):
            with open(cache_file, encoding="utf-8") as f:
                return json.load(f)

        # 腾讯日K优先（当前对 A 股历史K线最稳），AData / 新浪 / akshare 兜底
        history = self._history_from_tencent(code, days)
        if not history:
            history = self._history_from_adata(code, days)
        if not history:
            history = self._history_from_sina(code, days)
        if not history:
            history = self._history_from_akshare(code, days)

        if history:
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(history, f, ensure_ascii=False)
        return history

    def _history_from_akshare(self, code: str, days: int) -> List[Dict]:
        try:
            import akshare as ak
            end   = datetime.now().strftime("%Y%m%d")
            start = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
            df    = no_proxy_call(
                ak.stock_zh_a_hist,
                symbol=code, period="daily",
                start_date=start, end_date=end, adjust="qfq",
                timeout=12,
            )
            if df is None or df.empty:
                return []
            history = []
            for _, row in df.iterrows():
                history.append({
                    "date":       str(row.get("日期", "")),
                    "open":       self._f(row.get("开盘")),
                    "close":      self._f(row.get("收盘")),
                    "high":       self._f(row.get("最高")),
                    "low":        self._f(row.get("最低")),
                    "volume":     self._f(row.get("成交量")),
                    "change_pct": self._f(row.get("涨跌幅")),
                })
            return history
        except Exception as e:
            logger.debug(f"  [历史-AkShare {code}] 失败: {e}")
            return []

    def _history_from_adata(self, code: str, days: int) -> List[Dict]:
        """AData 日K线兜底源。"""
        try:
            import adata
            end = datetime.now().strftime("%Y-%m-%d")
            start = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
            df = adata.stock.market.get_market(
                stock_code=code,
                start_date=start,
                end_date=end,
                k_type=1,
                adjust_type=1,
            )
            if df is None or getattr(df, "empty", True):
                return []
            return self._parse_adata_history_df(df)
        except Exception as e:
            logger.debug(f"  [历史-AData {code}] 失败: {e}")
            return []

    def _parse_adata_history_df(self, df) -> List[Dict]:
        history = []
        for _, row in df.iterrows():
            date_str = str(row.get("trade_date", row.get("date", row.get("日期", "")))).strip()
            if not date_str:
                continue
            history.append({
                "date":       date_str[:10],
                "open":       self._f(row.get("open", row.get("开盘"))),
                "close":      self._f(row.get("close", row.get("收盘"))),
                "high":       self._f(row.get("high", row.get("最高"))),
                "low":        self._f(row.get("low", row.get("最低"))),
                "volume":     self._f(row.get("volume", row.get("成交量"))),
                "change_pct": self._f(row.get("change_pct", row.get("涨跌幅"))),
            })
        history.sort(key=lambda item: item["date"])
        return history

    def _history_from_tencent(self, code: str, days: int) -> List[Dict]:
        """腾讯证券复权日K线。"""
        session = no_proxy_session()
        try:
            prefix = "sh" if code.startswith(("6", "9")) else "sz"
            secid = f"{prefix}{code}"
            resp = session.get(
                "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                params={"param": f"{secid},day,,,{int(days)},qfq"},
                headers=_HEADERS,
                timeout=10,
            )
            data = resp.json()
            node = (data.get("data") or {}).get(secid) or {}
            rows = node.get("qfqday") or node.get("day") or []
            history = []
            for row in rows:
                if isinstance(row, list) and len(row) >= 5:
                    history.append({
                        "date":  str(row[0]),
                        "open":  self._f(row[1]),
                        "close": self._f(row[2]),
                        "high":  self._f(row[3]),
                        "low":   self._f(row[4]),
                        "volume": self._f(row[5]) if len(row) > 5 else 0.0,
                        "change_pct": 0.0,
                    })
            return history
        except Exception as e:
            logger.debug(f"  [历史-腾讯 {code}] 失败: {e}")
            return []

    def _history_from_sina(self, code: str, days: int) -> List[Dict]:
        """新浪财经历史K线"""
        session = no_proxy_session()
        try:
            prefix  = "sh" if code.startswith(("6", "9")) else "sz"
            end_str = datetime.now().strftime("%Y-%m-%d")
            sta_str = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
            url = (
                f"https://finance.sina.com.cn/realstock/company/"
                f"{prefix}{code}/hisdata/klc_kl.js"
                f"?d={end_str}"
            )
            resp = session.get(url, headers=_HEADERS, timeout=8)
            # 新浪返回 JS 格式，简单解析
            m = re.search(r'\[(.*)\]', resp.text, re.DOTALL)
            if not m:
                return []
            import ast
            rows = json.loads("[" + m.group(1) + "]")
            history = []
            for row in rows:
                if isinstance(row, list) and len(row) >= 5:
                    history.append({
                        "date":  str(row[0]),
                        "open":  self._f(row[1]),
                        "high":  self._f(row[2]),
                        "low":   self._f(row[3]),
                        "close": self._f(row[4]),
                        "volume": self._f(row[5]) if len(row) > 5 else 0.0,
                        "change_pct": 0.0,
                    })
            return history
        except Exception as e:
            logger.debug(f"  [历史-新浪 {code}] 失败: {e}")
            return []

    def get_current_price(self, code: str,
                          snapshot: Optional[Dict] = None) -> Optional[float]:
        if snapshot and code in snapshot:
            return snapshot[code].get("price")
        history = self.get_price_history(code, days=5)
        if history:
            return history[-1].get("close")
        return None

    @staticmethod
    def _f(val, default: float = 0.0) -> float:
        """安全转 float"""
        try:
            v = float(val)
            return v if v == v else default  # NaN check
        except Exception:
            return default

    @staticmethod
    def _normalize_code(val) -> str:
        """把 sz000001 / 000001.SZ / 1.0 等来源格式归一成 6 位代码。"""
        raw = str(val or "").strip()
        if not raw:
            return ""
        raw = raw.replace("sh", "").replace("sz", "").replace("SH", "").replace("SZ", "")
        raw = raw.split(".")[0]
        digits = re.sub(r"\D", "", raw)
        if not digits:
            return ""
        return digits[-6:].zfill(6)

    # 向后兼容旧方法名
    @staticmethod
    def _safe_float(val, default: float = 0.0) -> float:
        return StockUniverse._f(val, default)
