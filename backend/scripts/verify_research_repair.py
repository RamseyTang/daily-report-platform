"""Read-only real-data replay and deployment fingerprints, never submits research."""
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.research_admission import research_progress
from app.services.research_decision_contract import build_contract, disposition_issues
from app.services.research_watch_daily import build_daily_watch_context

db = sqlite3.connect('file:data/daily_report.db?mode=ro', uri=True)
db.row_factory = sqlite3.Row
task = db.execute("select * from manual_ai_tasks where task_type='pipeline_decision' and status='applied' order by id desc limit 1").fetchone()
inp, out = json.loads(task['input_json']), json.loads(task['output_json'])
old = inp['research_decision_contract']
new = build_contract(inp['candidate_pool'], (inp.get('state_audit',{}).get('tracker_current') or {}).get('active_watchlist') or [],
    research_ready=(inp.get('research_watch') or {}).get('ready_items') or [],
    market_date=next(iter(old['snapshots'].values()))['market_date'], decision_at=old['decision_at'])
progress = research_progress(out,new)
watch = build_daily_watch_context()
fingerprints = {}
for table in ('live_accounts','live_holdings','live_trades','live_trigger_candidates','positions'):
    values = [dict(r) for r in db.execute('SELECT * FROM '+table+' ORDER BY id')]
    fingerprints[table] = hashlib.sha256(json.dumps(values,sort_keys=True,default=str).encode()).hexdigest()
result = {'task_id':task['id'],'run_id':task['run_id'], 'replay_only':True,
    'current_queue':{k:watch.get(k) for k in ('available','revision','ready_ids','unchanged_research_ids','ready_budget_wait_ids','due_ids')},
    'priority_unchanged':new['priority_codes']==old['priority_codes'],
    'workflow_policy':new['workflow_policy'],'issues':disposition_issues(out,new),
    'progress':{k:v for k,v in progress.items() if k!='items'}, 'fingerprints':fingerprints,
    'source_fingerprint':hashlib.sha256((task['input_json']+task['output_json']+task['result_ref']).encode()).hexdigest()}
destination=Path('../.run/research-repair-'+sys.argv[1]+'.json')
destination.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps(result,ensure_ascii=False))
