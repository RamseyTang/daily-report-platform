"""Phase 2 配置：手动打分、旧门禁关闭、数据缺口降权、精简手动通道。旧值写入 _takeover_config_backup。"""
import datetime, json, os, sqlite3
DB = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "data", "daily_report.db")
SET = {"ai_mode.pipeline_main": ("manual", "ai_mode"), "process.legacy_manual_gates": ("off", "process"),
       "data_gaps.mode": ("downweight", "data_gaps"), "manual_ai.lean_scoring": ("on", "manual_ai")}
con = sqlite3.connect(DB)
cols = [r[1] for r in con.execute("pragma table_info(system_config)")]
for key, (val, cat) in SET.items():
    old = con.execute("select value from system_config where key=?", (key,)).fetchone()
    con.execute("insert into _takeover_config_backup(key, value, saved_at) values(?,?,?)",
                (key + "#p2", None if old is None else old[0], datetime.datetime.now().isoformat()))
    if old is None:
        fields = {"key": key, "value": json.dumps(val), "category": cat}
        if "description" in cols:
            fields["description"] = "takeover phase2"
        con.execute(f"insert into system_config({','.join(fields)}) values({','.join('?'*len(fields))})", list(fields.values()))
    else:
        con.execute("update system_config set value=? where key=?", (json.dumps(val), key))
    print(f"{key}: {None if old is None else json.loads(old[0])} -> {val}")
con.commit()
