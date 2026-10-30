"""Read-only compact audit of actual research decisions; no task/account writes."""
import collections
import json
import sqlite3
from datetime import datetime
from pathlib import Path

db = sqlite3.connect('file:data/daily_report.db?mode=ro', uri=True)
db.row_factory = sqlite3.Row
rows = []
occurrences = collections.Counter()
for task in db.execute("SELECT id,run_id,status,input_json,output_json,result_ref,created_at,applied_at FROM manual_ai_tasks WHERE task_type='pipeline_decision' AND created_at >= '2026-09-28' ORDER BY id"):
    inp, out, result = [json.loads(task[k] or '{}') for k in ('input_json','output_json','result_ref')]
    rec = out.get('rec_result') or {}
    contract = inp.get('research_decision_contract') or {}
    occurrences.update({r['code'] for r in inp.get('candidate_pool') or []})
    dispositions = rec.get('research_dispositions') or []
    counts = collections.Counter()
    assessed = 0
    for r in dispositions:
        counts[r.get('outcome','unknown')] += len(r.get('codes') or [])
        assessed += len(r.get('assessments') or {})
    rows.append(dict(task_id=task['id'],run_id=task['run_id'],status=task['status'],created_at=task['created_at'],applied_at=task['applied_at'],
        pool_count=len(inp.get('candidate_pool') or []),priority=contract.get('priority_codes'),
        proposed_buys=len(rec.get('buy_recommendations') or []),proposed_sells=len(rec.get('sell_recommendations') or []),
        assessment_count=assessed,dispositions=dict(counts),contract_version=contract.get('version'),
        decision_task_elapsed_minutes=round((datetime.fromisoformat(task['applied_at'])-datetime.fromisoformat(task['created_at'])).total_seconds()/60,1) if task['applied_at'] else None))
active = [dict(r) for r in db.execute("SELECT id,task_type,run_id,status FROM manual_ai_tasks WHERE status IN ('pending','submitted','applying','finalizing')")]
result = {'scope':'actual saved decisions since 2026-09-28; missing historical assessment is unknown, not rejection',
    'elapsed_limit':'task creation to apply includes pauses and human waiting; not model runtime or total pipeline duration',
    'summary':{'decision_tasks':len(rows),'proposed_buys':sum(r['proposed_buys'] for r in rows),
        'proposed_sells':sum(r['proposed_sells'] for r in rows),'distinct_pool_codes':len(occurrences),
        'most_repeated_pool_codes':occurrences.most_common(10)},'items':rows,'active_tasks':active}
path = Path('../.run/research-throughput-20261028.json')
path.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps(result,ensure_ascii=False))
