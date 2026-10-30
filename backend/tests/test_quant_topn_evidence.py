from app.services.quant_topn import build_rec, DEFAULTS


def _item(bucket):
    return {"code": "600000", "info": {"name": "X", "price": 10.0}, "score": 20, "event_bucket": bucket}


def test_quant_rec_has_executable_evidence_level():
    assert build_rec(_item("company_event"), dict(DEFAULTS))["evidence_level"] == "S2"
    assert build_rec(_item("sector_resonance"), dict(DEFAULTS))["evidence_level"] == "S3"
