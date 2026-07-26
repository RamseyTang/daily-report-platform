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
import math
import os
import sys
from typing import Dict, Any

# 允许 legacy 根目录下 import utils.*
_LEGACY_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _LEGACY_ROOT not in sys.path:
    sys.path.insert(0, _LEGACY_ROOT)
from utils.no_proxy_http import decode_response, no_proxy_call, no_proxy_session  # noqa: E402

logger = logging.getLogger(__name__)


def _num(value, default: float = 0.0) -> float:
    try:
        text = str(value).strip().replace(",", "").rstrip("%")
        parsed = float(text)
        return parsed if math.isfinite(parsed) else default
    except (TypeError, ValueError):
        return default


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
        except Exception as e:
            logger.warning(f"  [indices] 获取失败，指数数据标记为缺失: {type(e).__name__} {e}")
            return {}

    def _get_margin_data(self) -> Dict:
        """融资融券余额（近14天合计净流出）"""
        try:
            import akshare as ak
            # AKShare 1.18.x 的 detail_sse/detail_szse 已改为单日明细接口，不能再传
            # start_date/end_date。宏观接口直接返回完整日序列，跨版本也更稳定。
            df_sh = no_proxy_call(ak.macro_china_market_margin_sh, timeout=12, retries=1)
            df_sz = no_proxy_call(ak.macro_china_market_margin_sz, timeout=12, retries=1)
            if df_sh is None or df_sh.empty or df_sz is None or df_sz.empty:
                return {}

            def _recent(df):
                date_col = "日期" if "日期" in df.columns else df.columns[0]
                out = df.copy()
                out["_date"] = out[date_col].astype(str).str[:10]
                return out.sort_values("_date").tail(14)

            sh_rows = _recent(df_sh)
            sz_rows = _recent(df_sz)
            sh_latest = _num(sh_rows.iloc[-1].get("融资余额"))
            sz_latest = _num(sz_rows.iloc[-1].get("融资余额"))
            sh_first = _num(sh_rows.iloc[0].get("融资余额"))
            sz_first = _num(sz_rows.iloc[0].get("融资余额"))
            if sh_latest <= 0 or sz_latest <= 0:
                return {}

            total_latest = sh_latest + sz_latest
            total_first  = sh_first  + sz_first
            net_change   = (total_latest - total_first) / 1e8  # 亿元

            return {
                "sh_balance":   sh_latest / 1e8,
                "sz_balance":   sz_latest / 1e8,
                "total_balance":total_latest / 1e8,
                "net_change_14d": net_change,
                "as_of": max(str(sh_rows.iloc[-1]["_date"]), str(sz_rows.iloc[-1]["_date"])),
                "source": "akshare_macro_margin_sh_sz",
            }
        except Exception as e:
            logger.warning(f"  [margin] 获取失败，融资融券数据标记为缺失: {type(e).__name__} {e}")
            return {}

    def _get_sector_flow(self) -> list:
        """行业资金流：东财主源失败时回退同花顺，并明确较低传输信任。"""
        direct = self._get_sector_flow_direct()
        if direct:
            return direct
        try:
            import akshare as ak
            df = no_proxy_call(
                ak.stock_fund_flow_industry,
                symbol="即时",
                timeout=8, retries=2,
            )
            if df is None or df.empty:
                return []
            result = []
            for _, row in df.sort_values("净额", ascending=False).head(10).iterrows():
                name = str(row.get("行业", "")).strip()
                if not name:
                    continue
                result.append({
                    "name": name,
                    "flow": _num(row.get("净额")),
                    "change_pct": _num(row.get("行业-涨跌幅")),
                    "source": "ths_industry_fund_flow",
                    "trust_level": "secondary_low_transport",
                })
            return result
        except Exception as e:
            logger.warning(f"  [sector_flow] 东财与同花顺回退均不可用，板块资金流标记为缺失: {type(e).__name__} {e}")
            return []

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
                        "source": "eastmoney_push2",
                        "trust_level": "primary",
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
            df = no_proxy_call(ak.stock_hsgt_fund_flow_summary_em, timeout=10, retries=1)
            if df is None or df.empty:
                return {}
            date_col = "交易日" if "交易日" in df.columns else df.columns[0]
            latest_date = max(str(x)[:10] for x in df[date_col] if str(x).strip())
            rows = df[df[date_col].astype(str).str[:10] == latest_date]
            north_values = [_num(r.get("成交净买额")) for _, r in rows.iterrows() if str(r.get("资金方向")) == "北向"]
            south_values = [_num(r.get("成交净买额")) for _, r in rows.iterrows() if str(r.get("资金方向")) == "南向"]
            north = sum(north_values)
            south = sum(south_values)
            result = {
                "south_net_today": round(south, 4),
                "as_of": latest_date,
                "unit": "亿元",
                "source": "akshare_hsgt_fund_flow_summary_em",
            }
            # 北向净买额长期返回全 0 时通常是披露口径缺失，不应伪装成真实零流入。
            if north_values and any(abs(x) > 1e-9 for x in north_values):
                result["north_net_today"] = round(north, 4)
                result["north_net_available"] = True
            else:
                result["north_net_available"] = False
            return result
        except Exception as e:
            logger.debug(f"  [north_south] 失败: {e}")
            logger.warning("  [north_south] 获取失败，南北向资金标记为缺失")
            return {}

    def _get_hot_sectors(self) -> list:
        """热门概念资金流；名称列表不带涨跌幅，不得冒充实时热度。"""
        try:
            import akshare as ak
            df = no_proxy_call(ak.stock_fund_flow_concept, symbol="即时", timeout=8, retries=2)
        except Exception as e:
            logger.warning("  [hot_sectors] 同花顺概念资金流获取失败，热门概念标记为缺失: %s", e)
            return []
        if df is None or df.empty:
            logger.warning("  [hot_sectors] 同花顺概念资金流为空，热门概念标记为缺失")
            return []

        name_cols = ["概念名称", "行业", "板块名称", "name"]
        pct_cols = ["概念-涨跌幅", "行业-涨跌幅", "涨跌幅", "涨幅", "change_pct"]
        flow_cols = ["净额", "主力净流入"]

        name_col = next((c for c in name_cols if c in df.columns), None)
        pct_col  = next((c for c in pct_cols  if c in df.columns), None)
        flow_col = next((c for c in flow_cols if c and c in df.columns), None)

        if not name_col or not pct_col:
            logger.warning(
                "  [hot_sectors] 返回字段不完整，热门概念标记为缺失: columns=%s",
                list(df.columns),
            )
            return []

        try:
            df = df.sort_values(pct_col, ascending=False)
        except Exception:
            logger.warning("  [hot_sectors] 概念资金流排序失败，热门概念标记为缺失")
            return []

        result = []
        for _, row in df.head(10).iterrows():
            try:
                result.append({
                    "name":       str(row.get(name_col, "")),
                    "change_pct": _num(row.get(pct_col), default=float("nan")),
                    "flow": _num(row.get(flow_col)) if flow_col else None,
                    "main_stocks": str(row.get("领涨股", "")),
                    "source": "ths_concept_fund_flow",
                    "trust_level": "secondary_low_transport",
                })
            except Exception:
                continue
        return [row for row in result if row["name"] and math.isfinite(row["change_pct"])]

    def _get_commodities(self) -> Dict:
        """大宗商品价格（原油、黄金）"""
        try:
            import akshare as ak
            df = no_proxy_call(ak.futures_global_spot_em, timeout=15, retries=1)
            if df is None or df.empty or "代码" not in df.columns:
                return {}

            def _contract_price(code: str) -> float:
                rows = df[df["代码"].astype(str) == code]
                return _num(rows.iloc[0].get("最新价")) if not rows.empty else 0.0

            oil_price = _contract_price("CL00Y") or _contract_price("QM00Y")
            gold_price = _contract_price("GC00Y") or _contract_price("QO00Y")
            result = {"source": "akshare_futures_global_spot_em"}
            if oil_price > 0:
                result["crude_oil"] = oil_price
            if gold_price > 0:
                result["gold"] = gold_price
            if len(result) == 1:
                return {}
            return result
        except Exception as e:
            logger.debug(f"  [commodities] 失败: {e}")
            logger.warning("  [commodities] 获取失败，大宗商品标记为缺失")
            return {}

    def _get_forex(self) -> Dict:
        """主要外汇汇率"""
        try:
            session = no_proxy_session()
            response = session.get(
                "https://hq.sinajs.cn/list=fx_susdcny",
                headers={"Referer": "https://finance.sina.com.cn/"},
                timeout=8,
            )
            response.raise_for_status()
            text = decode_response(response)
            payload = text.split('"', 2)[1] if '"' in text else ""
            fields = payload.split(",")
            usd_cny = _num(fields[1]) if len(fields) > 1 else 0.0
            as_of = fields[-1].strip() if fields else ""
        except Exception as e:
            logger.warning(f"  [forex] 获取失败，汇率标记为缺失: {type(e).__name__} {e}")
            return {}

        return {
            "usd_cny": usd_cny,
            "as_of": as_of,
            "source": "sina_fx_susdcny",
        } if usd_cny > 0 else {}

    def _fallback(self, key: str) -> Any:
        """各字段离线兜底数据。

        这里不能返回写死的市场数值。假行情进入 AI prompt 后会被当成真实市场状态，
        宁可显式缺失，也不要用示例值污染判断。
        """
        defaults = {
            "indices":     {},
            "margin":      {},
            "sector_flow": [],
            "north_south": {},
            "hot_sectors": [],
            "commodities": {},
            "forex":       {},
        }
        return defaults.get(key, {})
