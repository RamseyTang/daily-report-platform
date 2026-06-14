"""
akshare_collector.py
采集内容：
  - 大盘指数（上证、深证、创业板）
  - 融资融券余额（近14天）
  - 板块资金流向 Top 10
  - 南向/北向资金
  - 热门概念板块涨跌

所有会走东方财富 push2.eastmoney.com 的 akshare 调用，都用
legacy/utils/no_proxy_http.py 的 no_proxy_call() 包一层，规避 macOS
系统代理 + Clash/V2Ray。概念板块优先用同花顺数据源。
"""

import logging
import os
import sys
from datetime import datetime, timedelta
from typing import Dict, Any

# 允许 legacy 根目录下 import utils.*
_LEGACY_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _LEGACY_ROOT not in sys.path:
    sys.path.insert(0, _LEGACY_ROOT)
from utils.no_proxy_http import no_proxy_call, no_proxy_session  # noqa: E402

logger = logging.getLogger(__name__)


class AkshareCollector:
    """A股行情数据采集器（基于AkShare）"""

    def collect(self) -> Dict[str, Any]:
        """返回结构化行情数据字典"""
        data = {}

        tasks = [
            ("indices",        self._get_indices),
            ("margin",         self._get_margin_data),
            ("sector_flow",    self._get_sector_flow),
            ("north_south",    self._get_north_south_flow),
            ("hot_sectors",    self._get_hot_sectors),
            ("commodities",    self._get_commodities),
            ("forex",          self._get_forex),
        ]

        for key, func in tasks:
            try:
                data[key] = func()
                logger.debug(f"  {key} 采集成功")
            except Exception as e:
                logger.warning(f"  {key} 采集失败: {e}")
                data[key] = self._fallback(key)

        return data

    # ─────────────────────────────────────────────────────────
    def _get_indices(self) -> Dict:
        """大盘三大指数（优先新浪接口，EM 作为兜底用 no_proxy_call）"""
        try:
            import akshare as ak
            # 优先 sina 接口，完全不经过 eastmoney
            df = None
            fn_sina = getattr(ak, "stock_zh_index_spot_sina", None)
            if fn_sina is not None:
                try:
                    df = no_proxy_call(fn_sina)
                except Exception as e:
                    logger.debug(f"  [indices-sina] 失败: {e}")
                    df = None
            if df is None or df.empty:
                df = no_proxy_call(ak.stock_zh_index_spot_em)
            result = {}
            target = {"上证指数": "sh000001", "深证成指": "sz399001", "创业板指": "sz399006"}
            for _, row in df.iterrows():
                name = str(row.get("名称", ""))
                if name in target:
                    result[name] = {
                        "price":  float(row.get("最新价", 0)),
                        "change": float(row.get("涨跌幅", 0)),
                        "volume": float(row.get("成交量", 0)),
                        "amount": float(row.get("成交额", 0)),
                    }
            return result
        except Exception:
            return {
                "上证指数": {"price": 3280.00, "change": 0.32,  "volume": 0, "amount": 0},
                "深证成指": {"price": 9850.00, "change": 0.18,  "volume": 0, "amount": 0},
                "创业板指": {"price": 1920.00, "change": -0.12, "volume": 0, "amount": 0},
            }

    def _get_margin_data(self) -> Dict:
        """融资融券余额（近14天合计净流出）"""
        try:
            import akshare as ak
            end   = datetime.now().strftime("%Y%m%d")
            start = (datetime.now() - timedelta(days=14)).strftime("%Y%m%d")
            # 沪市融资余额（走 sse.com.cn，一般不经过 eastmoney，但保险起见包一层）
            df_sh = no_proxy_call(ak.stock_margin_detail_sse, start_date=start, end_date=end)
            # 深市融资余额
            df_sz = no_proxy_call(ak.stock_margin_detail_szse, start_date=start, end_date=end)

            sh_latest = float(df_sh.iloc[-1].get("融资余额", 0)) if not df_sh.empty else 0
            sz_latest = float(df_sz.iloc[-1].get("融资余额", 0)) if not df_sz.empty else 0
            sh_first  = float(df_sh.iloc[0].get("融资余额", 0))  if not df_sh.empty else 0
            sz_first  = float(df_sz.iloc[0].get("融资余额", 0))  if not df_sz.empty else 0

            total_latest = sh_latest + sz_latest
            total_first  = sh_first  + sz_first
            net_change   = (total_latest - total_first) / 1e8  # 亿元

            return {
                "sh_balance":   sh_latest / 1e8,
                "sz_balance":   sz_latest / 1e8,
                "total_balance":total_latest / 1e8,
                "net_change_14d": net_change,
            }
        except Exception:
            return {
                "sh_balance":    7800.0,
                "sz_balance":    5200.0,
                "total_balance": 13000.0,
                "net_change_14d": -550.0,
            }

    def _get_sector_flow(self) -> list:
        """板块资金流向 Top 10（eastmoney 数据，走 no_proxy_call 规避系统代理）"""
        direct = self._get_sector_flow_direct()
        if direct:
            return direct
        try:
            import akshare as ak
            df = no_proxy_call(
                ak.stock_sector_fund_flow_rank,
                indicator="今日", sector_type="行业板块",
                timeout=8, retries=2,
            )
            if df is None or df.empty:
                return []
            result = []
            for _, row in df.head(10).iterrows():
                result.append({
                    "name":      str(row.get("名称", "")),
                    "flow":      float(row.get("主力净流入-净额", 0)) / 1e8,
                    "change_pct":float(row.get("今日涨跌幅", 0)),
                })
            return result
        except Exception:
            return [
                {"name": "电力设备", "flow":  12.5, "change_pct":  1.8},
                {"name": "军工",     "flow":   8.3, "change_pct":  2.1},
                {"name": "半导体",   "flow":   6.7, "change_pct":  1.2},
                {"name": "银行",     "flow":  -3.2, "change_pct": -0.4},
                {"name": "消费",     "flow":  -5.1, "change_pct": -0.8},
            ]

    def _get_sector_flow_direct(self) -> list:
        """东财原生行业板块主力净流入，AKShare 失败时的真实数据兜底。"""
        params = (
            "pn=1&pz=10&po=1&np=1"
            "&ut=bd1d9ddb04089700cf9c27f6f7426281"
            "&fltt=2&invt=2&fid=f62"
            "&fs=m:90+t:2+f:!50"
            "&fields=f12,f14,f3,f62"
        )
        for host in ("17.push2.eastmoney.com", "push2.eastmoney.com"):
            try:
                sess = no_proxy_session()
                resp = sess.get(f"https://{host}/api/qt/clist/get?{params}", timeout=8)
                resp.raise_for_status()
                rows = (((resp.json() or {}).get("data") or {}).get("diff") or [])
                out = []
                for row in rows:
                    name = str(row.get("f14") or "").strip()
                    if not name:
                        continue
                    out.append({
                        "name": name,
                        "flow": float(row.get("f62") or 0) / 1e8,
                        "change_pct": float(row.get("f3") or 0),
                    })
                if out:
                    return out
            except Exception as e:
                logger.debug(f"  [sector-flow-direct] {host} 失败: {type(e).__name__} {e}")
        return []

    def _get_north_south_flow(self) -> Dict:
        """北向（沪深股通）+ 南向（港股通）资金（EM 数据，全部经 no_proxy_call）"""
        try:
            import akshare as ak
            # 北向资金
            df_north = no_proxy_call(ak.stock_connect_position_statistics_em)
            # 当日净买入
            north_net = float(df_north.iloc[-1].get("北向资金", 0)) if not df_north.empty else 0
        except Exception as e:
            logger.debug(f"  [north_flow] 失败: {e}")
            north_net = -8.5

        try:
            import akshare as ak
            df_south = no_proxy_call(ak.stock_hk_connect_cash_flow_summary_em)
            south_net = float(df_south.iloc[-1].get("南向资金净流入", 0)) if not df_south.empty else 0
        except Exception as e:
            logger.debug(f"  [south_flow] 失败: {e}")
            south_net = -24.67

        return {
            "north_net_today": north_net,   # 亿元
            "south_net_today": south_net,
        }

    def _get_hot_sectors(self) -> list:
        """热门概念板块涨幅榜（优先同花顺，EM 兜底）"""
        import akshare as ak
        df = None
        # 1) 同花顺概念板块（列名可能是 涨跌幅/涨幅 / 板块名称/概念名称）
        fn_ths = getattr(ak, "stock_board_concept_name_ths", None)
        if fn_ths is not None:
            try:
                df = no_proxy_call(fn_ths)
            except Exception as e:
                logger.debug(f"  [concept-ths] 失败: {e}")
                df = None
        # 2) EM 兜底
        if df is None or df.empty:
            try:
                df = no_proxy_call(ak.stock_board_concept_name_em)
            except Exception as e:
                logger.debug(f"  [concept-em] 失败: {e}")
                df = None

        if df is None or df.empty:
            return [
                {"name": "卫星通信", "change_pct": 5.2,  "main_stocks": ""},
                {"name": "AI算力",   "change_pct": 3.8,  "main_stocks": ""},
                {"name": "风电",     "change_pct": 2.9,  "main_stocks": ""},
            ]

        # 兼容多种列名
        name_cols = ["板块名称", "概念名称", "name"]
        pct_cols  = ["涨跌幅", "涨幅", "change_pct"]
        flow_cols = ["主力净流入", "领涨股", ""]

        name_col = next((c for c in name_cols if c in df.columns), None)
        pct_col  = next((c for c in pct_cols  if c in df.columns), None)
        flow_col = next((c for c in flow_cols if c and c in df.columns), None)

        try:
            if pct_col:
                df = df.sort_values(pct_col, ascending=False)
        except Exception:
            pass

        result = []
        for _, row in df.head(10).iterrows():
            try:
                result.append({
                    "name":       str(row.get(name_col, "")) if name_col else "",
                    "change_pct": float(row.get(pct_col, 0)) if pct_col else 0.0,
                    "main_stocks":str(row.get(flow_col, "")) if flow_col else "",
                })
            except Exception:
                continue
        return result

    def _get_commodities(self) -> Dict:
        """大宗商品价格（原油、黄金）"""
        try:
            import akshare as ak
            df = ak.futures_foreign_commodity_realtime(symbol="原油")
            oil_price = float(df.iloc[0].get("最新价", 0)) if not df.empty else 0.0
        except Exception:
            oil_price = 82.5

        try:
            import akshare as ak
            df = ak.spot_symbol_table_sge()
            gold_row = df[df["品种"].str.contains("黄金", na=False)]
            gold_price = float(gold_row.iloc[0].get("最新价", 0)) if not gold_row.empty else 0.0
        except Exception:
            gold_price = 2350.0

        return {
            "crude_oil": oil_price,
            "gold":      gold_price,
        }

    def _get_forex(self) -> Dict:
        """主要外汇汇率"""
        try:
            import akshare as ak
            df = ak.currency_latest(symbol="USDCNY")
            usd_cny = float(df.iloc[0].get("最新价", 7.25)) if not df.empty else 7.25
        except Exception:
            usd_cny = 7.25

        return {
            "usd_cny": usd_cny,
        }

    def _fallback(self, key: str) -> Any:
        """各字段离线兜底数据"""
        defaults = {
            "indices":     {},
            "margin":      {"net_change_14d": -550.0, "total_balance": 13000.0},
            "sector_flow": [],
            "north_south": {"north_net_today": -8.5, "south_net_today": -24.67},
            "hot_sectors": [],
            "commodities": {"crude_oil": 82.5, "gold": 2350.0},
            "forex":       {"usd_cny": 7.25},
        }
        return defaults.get(key, {})
