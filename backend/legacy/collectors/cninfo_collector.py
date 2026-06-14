"""
cninfo_collector.py
巨潮资讯网采集器
- quickNews 接口返回空/非JSON时自动降级到公告列表
- 公告列表支持分页采集
"""

import logging
import os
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

    def __init__(self):
        self.session = no_proxy_session()
        self.session.headers.update(HEADERS)

    # ──────────────────────────────────────────────────────────
    def collect_news(self) -> List[Dict[str, Any]]:
        """采集今日巨潮快讯 + 公告列表。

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
            announcements = self._collect_announcements_today()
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
        stocks = []
        for url, market in [
            ("https://www.cninfo.com.cn/new/data/szse_stock.json", "深市"),
            ("https://www.cninfo.com.cn/new/data/sse_stock.json",  "沪市"),
            ("https://www.cninfo.com.cn/new/data/bse_stock.json",  "北交所"),
        ]:
            stocks += self._fetch_stock_json(url, market)

        if exclude_st:
            before = len(stocks)
            stocks = [s for s in stocks
                      if not any(kw in s.get("name", "").upper()
                                 for kw in ["ST", "退市", "退", "B股"])]
            logger.info(f"  [全量股票] {before} 只 → 去ST后 {len(stocks)} 只")
        return stocks

    def _fetch_stock_json(self, url: str, market: str) -> List[Dict]:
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
                        "market": market,
                    })
            logger.info(f"  [{market}] {len(result)} 只")
            return result
        except Exception as e:
            logger.warning(f"  [{market}股票列表] 失败: {e}")
            return []

    # ──────────────────────────────────────────────────────────
    def _collect_announcements_today(self, pages: int = None) -> List[Dict]:
        """今日全量公告（POST分页）

        巨潮该接口实际最大稳定 pageSize 是 30；传 50 会出现“每页都返回第一页”
        的异常表现，导致翻到 pages 上限但去重后只有 30 条。
        默认最多 100 页作为保护，但优先按接口返回的 totalpages/hasMore 停止。
        """
        if pages is None:
            pages = _env_int("CNINFO_ANNOUNCEMENT_MAX_PAGES", 100)

        page_size = min(_env_int("CNINFO_ANNOUNCEMENT_PAGE_SIZE", 30), 30)
        news = []
        url  = f"{self.BASE}/new/hisAnnouncement/query"
        today = _today_str()  # P1-5：每次调用都动态求值
        reached_cap = False
        empty_pages = 0
        seen = set()
        for page in range(1, pages + 1):
            try:
                data = {
                    "pageNum": page, "pageSize": page_size,
                    "column": "szse", "tabName": "fulltext",
                    "plate": "", "stock": "", "searchkey": "",
                    "secid": "", "category": "", "trade": "",
                    "seDate": f"{today}~{today}",
                    "sortName": "time", "sortType": "desc",
                    "isHLtitle": True,
                }
                resp     = self.session.post(url, data=data, timeout=12)
                payload = resp.json()
                ann_list = payload.get("announcements", [])
                try:
                    total_pages = int(payload.get("totalpages") or 0)
                except Exception:
                    total_pages = 0
                has_more = payload.get("hasMore")
                if not ann_list:
                    empty_pages += 1
                    if empty_pages >= 2:
                        break
                    time.sleep(0.2)
                    continue
                empty_pages = 0
                if page == pages and (has_more is True or (total_pages and page < total_pages)):
                    reached_cap = True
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
                        ptime = today + " 00:00:00"
                    news.append({
                        "title":    f"【公告】{ann.get('secName','')}({ann.get('secCode','')}): {title}",
                        "content":  title,
                        "pub_time": ptime,
                        "source":   "巨潮公告",
                        "url":      self.BASE + "/new/disclosure/detail?announcementId="
                                    + str(ann.get("announcementId", "")),
                    })
                if page > 1 and page_new == 0:
                    logger.warning(
                        f"  [巨潮公告] p{page} 与前页重复，提前停止（pageSize={page_size}，"
                        f"totalpages={total_pages or '未知'}）"
                    )
                    break
                if total_pages and page >= total_pages:
                    break
                if has_more is False:
                    break
                time.sleep(0.15)
            except Exception as e:
                logger.warning(f"  [巨潮公告 p{page}] 失败: {e}")
                break
        logger.info(f"  [巨潮公告] 采集 {len(news)} 条")
        if reached_cap:
            logger.warning(f"  [巨潮公告] 达到分页上限 pages={pages}，当天公告可能仍未取完")
        return news
