"""p8-3: policy → beneficiary sector map (reporting default)."""
from app.services.policy_beneficiary import (
    suggest_beneficiary_sectors, merge_sector_for_persist, enrich_dump_news_row,
)


def test_symposium_maps_to_broker_sectors():
    title = "央行、证监会将于明天召开座谈会 研究推动支持资本市场工具使用"
    bens = suggest_beneficiary_sectors(title)
    assert "券商" in bens
    assert "证券" in bens


def test_repo_loan_maps_to_broker():
    bens = suggest_beneficiary_sectors("央行将召开股票回购增持再贷款座谈会")
    assert "券商" in bens


def test_reporting_only_keeps_primary_sector():
    merged = merge_sector_for_persist("政策", ["券商", "证券"], affects_selection=False)
    assert merged == "政策"
    merged_on = merge_sector_for_persist("政策", ["券商", "证券"], affects_selection=True)
    assert "券商" in merged_on


def test_dump_row_gets_bsec_hint():
    row = enrich_dump_news_row({
        "i": 1, "t": "央行明日启动第三次证券、基金、保险公司互换便利操作招标",
        "k": "policy", "c": "",
    })
    assert "bsec" in row
    assert "券商" in row["bsec"]
