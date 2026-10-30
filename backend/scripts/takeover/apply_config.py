"""Phase 1 配置变更 + 取消卡住的 run（单事务，可回滚：见 rollback_config.py）。不打印任何密钥。"""
import json, sqlite3, sys, datetime
db = sys.argv[1] if len(sys.argv) > 1 else r"backend\data\daily_report.db"
c = sqlite3.connect(db, timeout=30)
SET = {
    "scoring.high_value_threshold": 8, "scoring.mid_value_threshold": 6.5,
    "ai_mode.pipeline_main": "api", "ai_mode.phase_c": "api", "ai_mode.live_advice": "api", "ai_mode.stock_analysis": "api",
    "admission.mode": "quant_topn", "admission.top_n": 5, "news.prefilter_max_items": 300,
    "trading.mode": "paper", "ai.batch_score_size": 40,
}
STUCK = (129, 134, 135, 157, 163)
now = datetime.datetime.now().isoformat(timespec="seconds")
with c:
    before = dict(c.execute("select key, value from system_config where key in (%s)" % ",".join("?" * len(SET)), list(SET)).fetchall())
    c.execute("create table if not exists _takeover_config_backup(key text, value text, saved_at text)")
    c.executemany("insert into _takeover_config_backup values (?,?,?)", [(k, before.get(k), now) for k in SET])
    for k, v in SET.items():
        c.execute("insert into system_config(key, value) values(?, ?) on conflict(key) do update set value=excluded.value",
                  (k, json.dumps(v, ensure_ascii=False)))
    st = c.execute("select id, status from analysis_runs where id in (%s)" % ",".join("?" * len(STUCK)), STUCK).fetchall()
    c.execute("update manual_ai_tasks set status='cancelled', error_msg=coalesce(error_msg,'') || ' [takeover: run cancelled]' "
              "where run_id in (%s) and status in ('pending','submitted','failed')" % ",".join("?" * len(STUCK)), STUCK)
    nt = c.execute("select changes()").fetchone()[0]
    c.execute("update analysis_runs set status='failed', completed_at=?, error_msg=? where id in (%s) and status='manual_waiting'"
              % ",".join("?" * len(STUCK)), (now, "takeover 2026-10-30: 手动打分流程废止，run 取消（未补跑）", *STUCK))
    nr = c.execute("select changes()").fetchone()[0]
print("stuck runs before:", st, "| runs cancelled:", nr, "| tasks cancelled:", nt)
for k in SET:
    print(k, "=", c.execute("select value from system_config where key=?", (k,)).fetchone()[0])
print("live_accounts paused:", c.execute("select id, auto_execution_paused from live_accounts").fetchall())
