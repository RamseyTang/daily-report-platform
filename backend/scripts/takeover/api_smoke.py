"""API 打分冒烟测试：最多 20 条新闻，单批调用一次，打印分数与 token 用量。不写库、不发通知。"""
import os, sys, re, json, time
HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path[:0] = [HERE]
from app.utils.legacy_bridge import init_legacy_path, patch_legacy_config
init_legacy_path()
from app.database import SessionLocal
from app.services.config_service import get_ai_config_dict, get_scoring_config_dict
from app.services.pipeline_service import _analysis_from_db
from app.services.news_prefilter import prefilter
db = SessionLocal()
patch_legacy_config(ai_config=get_ai_config_dict(db), scoring_config=get_scoring_config_dict(db))
from analyzer.claude_analyzer import ClaudeAnalyzer
run_id = int(sys.argv[1]) if len(sys.argv) > 1 else 162
raw = [{k: n.get(k) for k in ("title", "content", "source", "pub_time", "url")} for n in _analysis_from_db(db, run_id)[0]]
sample, _ = prefilter(raw, max_items=20)
sample = sample[:20]
a = ClaudeAnalyzer(); a.retry_max = 1
from urllib.parse import urlparse
print(f"model_light={a.model_light} host={urlparse(str(getattr(a,'base_url','') or '')).netloc or '?'} sample={len(sample)} thresholds={a.high_value_threshold}/{a.mid_value_threshold}")
t = time.time()
try:
    res = a._score_news_subset(sample, "smoke")
    print(f"OK {len(res)} results in {time.time()-t:.1f}s")
    for n, r in zip(sample, res):
        print(f"  {r.get('score')!s:>4} {r.get('sentiment','')} | {n['title'][:50]}")
except Exception as e:
    msg = re.sub(r"(sk-|Bearer\s+)[A-Za-z0-9_\-]+", r"\1***", str(e))[:300]
    print("API_FAILED", type(e).__name__, msg)
try:
    from utils import ai_usage
    data = ai_usage._load()
    calls = data.get("calls") if isinstance(data, dict) else None
    last = (calls or [])[-3:]
    print("usage(last calls):", json.dumps([{k: c.get(k) for k in ("ts","stage","model","prompt_tokens","completion_tokens","total_tokens","finish_reason")} for c in last], ensure_ascii=False))
except Exception as e:
    print("usage read failed", type(e).__name__)
