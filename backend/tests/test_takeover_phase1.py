from app.services.news_prefilter import prefilter, dropped_as_scored
from app.services.quant_topn import quant_topn
from app.services.trigger_monitor import candidate_automation_issue


def test_prefilter_dedupes_and_caps():
    news = [{"title": f"公司A签订重大合同{i % 5}号", "source": "cninfo"} for i in range(50)]
    news += [{"title": "午评：三大指数震荡", "source": "sina"}]
    news += [{"title": f"普通消息{i}", "source": "finnhub"} for i in range(400)]
    keep, dropped = prefilter(news, max_items=300)
    assert len(keep) == 300
    assert len(keep) + len(dropped) == len(news)
    reasons = {r for _, r in dropped}
    assert "dup" in reasons and "noise" in reasons
    low = dropped_as_scored(dropped)
    assert all(x["score"] == 2.0 and x["rule"].startswith("prefilter:") for x in low)


def test_prefilter_noop_when_small():
    news = [{"title": "a"}, {"title": "b"}]
    keep, dropped = prefilter(news, max_items=300)
    assert keep == news and dropped == []


def _item(code, score, bucket="company_event", chg=1.0, name="测试股份"):
    return {"code": code, "score": score, "event_bucket": bucket, "forced": False, "sector": "电子",
            "reasons": ["新闻直连1"], "info": {"name": name, "price": 10.0, "change_pct": chg}}


def test_quant_topn_picks_and_excludes():
    details = [_item("600001", 30), _item("600002", 25, chg=9.9), _item("600003", 20, bucket="market_factor"),
               _item("600004", 18, name="*ST坏"), _item("600005", 15), _item("600006", 12),
               _item("600007", 11), _item("600008", 10), _item("600009", 9)]
    res = quant_topn(details, existing_codes=["600005"], config={"top_n": 5, "sector_cap": 0})  # 同行业样本，关闭行业上限
    codes = [r["code"] for r in res["buy_recommendations"]]
    assert codes == ["600001", "600006", "600007", "600008", "600009"]
    ex = res["admission_stats"]["excluded"]
    assert ex["chasing_or_limit_up"] == 1 and ex["no_news_catalyst"] == 1 and ex["st"] == 1


def test_quant_topn_rules_pass_existing_automation_gate():
    rec = quant_topn([_item("600001", 30)])["buy_recommendations"][0]
    item = dict(rec, ref_price=10.0)
    assert candidate_automation_issue(item, rec["trigger_rule"]) == ""
    assert rec["buy_price"] == 9.8 and rec["stop_loss"] == 9.21 and rec["target_price"] == 10.78  # 限价入场：按买入价计
