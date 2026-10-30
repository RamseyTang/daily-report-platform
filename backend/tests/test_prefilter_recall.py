from app.services import news_prefilter as pf


def _setup():
    pf.set_company_names(["中际旭创", "万  科Ａ", "东吴证券", "贵州茅台", "博盈特焊", "华曙高科-U"])


def _noise(n):
    return [{"title": f"【公告】某某股份(60{i:04d}): 第{i}届董事会第三次会议决议公告", "source": "巨潮公告"} for i in range(n)]


def test_material_flash_beats_routine_announcements():
    _setup()
    news = _noise(50) + [
        {"title": "中际旭创：第三季度净利润85.87亿元，同比增长173.74%", "source": "同花顺"},
        {"title": "万科A：第三季度净亏损89.9亿元，前三季度净亏损239.44亿元", "source": "华尔街见闻"},
        {"title": "博盈特焊拟重大资产重组，周五复牌", "source": "新浪财经"},
    ] + [{"title": f"欧洲央行官员第{i}次讲话谈通胀前景与利率路径", "source": "华尔街见闻"} for i in range(20)]
    kept, dropped, stats = pf.prefilter_with_stats(news, max_items=5, hard_cap=10, reserve=1)
    titles = [n["title"] for n in kept]
    assert any("中际旭创" in t for t in titles)
    assert any("万科A" in t for t in titles)
    assert any("博盈特焊" in t for t in titles)
    reasons = {w for _, w in dropped}
    assert "routine_announcement" in reasons
    assert len(kept) + len(dropped) == len(news)


def test_cap_raised_for_must_keep_and_logged():
    names = [f"{chr(0x4e00 + i * 7)}{chr(0x4e00 + i * 11)}科技" for i in range(12)]
    pf.set_company_names(names)
    news = [{"title": f"{names[i]}：拟以1亿元-2亿元回购公司股份", "source": "同花顺"} for i in range(12)]
    news += [{"title": f"普通评论{i}{chr(0x4e00 + i * 13)}{chr(0x4e00 + i * 17)}", "source": "新浪财经"} for i in range(30)]
    kept, dropped, stats = pf.prefilter_with_stats(news, max_items=5, hard_cap=15, reserve=2)
    assert stats["raised"] is True and stats["must_keep"] == 12
    assert len(kept) == 14 and "上限提高" in stats["reason"]
    assert sum(1 for n in kept if n["_prefilter"]["tier"] == "A") == 12
    kept2, dropped2, stats2 = pf.prefilter_with_stats(news, max_items=5, hard_cap=8, reserve=2)
    assert len(kept2) == 8 and any(w == "over_hard_cap" for _, w in dropped2)


def test_research_reports_not_collapsed_by_broker_name():
    _setup()
    news = [
        {"title": "【研报】东吴证券对嘉元科技评级买入: 2026年三季报点评：盈利显著提升", "source": "东方财富研报"},
        {"title": "【研报】东吴证券对国轩高科评级买入: 2026年三季报点评：Q3业绩符合预期", "source": "东方财富研报"},
    ] + _noise(10)
    kept, dropped, _ = pf.prefilter_with_stats(news, max_items=3, hard_cap=3, reserve=1)
    assert sum("研报" in n["title"] for n in kept) == 2


def test_same_company_near_duplicate_keeps_longer():
    _setup()
    news = [
        {"title": "中际旭创：前三季度归母净利润222.38亿元，同比增长211.81%", "source": "华尔街见闻"},
        {"title": "中际旭创：第三季度净利润85.87亿元，同比增长173.74%", "source": "同花顺",
         "content": "中际旭创公告，第三季度营收278亿元，净利润85.87亿元，同比增长173.74%；前三季度净利润222.38亿元。"},
    ] + _noise(10)
    kept, dropped, _ = pf.prefilter_with_stats(news, max_items=2, hard_cap=2, reserve=0)
    zj = [n for n in kept if "中际旭创" in n["title"]]
    assert len(zj) == 1 and zj[0]["source"] == "同花顺"
    assert any(w == "near_dup" for _, w in dropped)
