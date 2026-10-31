r"""p6 数据修正（只追加/可回滚，不删除原始数据）。
1. scoring.* 权重改为 0.30/0.25/0.20/0.15/0.10（原值以 <key>#p6 写入 _takeover_config_backup，
   回滚：python backend\scripts\takeover\rollback_config.py --tag p6）。
2. run 170 推荐标注为无效（新表 recommendation_annotations，原 recommendations 不改）。
3. run_guard 回填 2026-10-30 run 166-170 的打分哈希（historic），让“同日重复使用同一打分结果”守卫生效。
用法（backend 目录）：.venv\Scripts\python.exe scripts\migrations\p6_data_fixes.py
"""
import hashlib, json, os, sqlite3

HERE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DB = os.path.join(HERE, "data", "daily_report.db")
WEIGHTS = {"scoring.market_impact": "0.3", "scoring.certainty": "0.25", "scoring.timeliness": "0.2",
           "scoring.actionability": "0.15", "scoring.scarcity": "0.1"}
RUN170_NOTE = ("p6 审计：run 170 于 2026-10-30 20:11 按旧入场规则（收盘×0.98、无趋势过滤）生成；strategy.* 新配置 22:51 才写入，"
               "22:52 复核时 5 只全部因趋势破坏取消。该批推荐不符合现行规则，视为无效，仅保留作记录。")


def _hash(s):
    try:
        o = json.loads(s)
    except Exception:
        return hashlib.sha256((s or "").encode()).hexdigest()[:16]
    if isinstance(o, dict):
        o = {k: v for k, v in o.items() if not str(k).startswith("_")}
    return hashlib.sha256(json.dumps(o, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


def main():
    con = sqlite3.connect(DB)
    with con:
        for k, v in WEIGHTS.items():
            old = con.execute("select value from system_config where key=?", (k,)).fetchone()
            if not con.execute("select 1 from _takeover_config_backup where key=?", (k + "#p6",)).fetchone():
                con.execute("insert into _takeover_config_backup(key, value, saved_at) values (?, ?, datetime('now','localtime'))",
                            (k + "#p6", old[0] if old else None))
            if old:
                con.execute("update system_config set value=?, updated_at=datetime('now','localtime') where key=?", (v, k))
            else:
                con.execute("insert into system_config(key, value, category, description, updated_at) values (?, ?, 'scoring', 'p6', datetime('now','localtime'))", (k, v))
        print("weights:", con.execute("select key, value from system_config where key like 'scoring.%' order by key").fetchall())

        con.execute("create table if not exists recommendation_annotations (id integer primary key autoincrement, rec_id integer, "
                    "run_id integer, code varchar(10), status varchar(20), note text, created_at timestamp default (datetime('now','localtime')))")
        if not con.execute("select 1 from recommendation_annotations where run_id=170").fetchone():
            for rid, code in con.execute("select id, code from recommendations where run_id=170").fetchall():
                con.execute("insert into recommendation_annotations(rec_id, run_id, code, status, note) values (?, 170, ?, 'invalid', ?)",
                            (rid, code, RUN170_NOTE))
        print("run170 annotations:", con.execute("select count(*) from recommendation_annotations where run_id=170").fetchone())

        con.execute("create table if not exists run_guard (id integer primary key autoincrement, run_id integer, run_date varchar(10), "
                    "phase varchar(20), config_hash varchar(64), scoring_hash varchar(64), forced integer default 0, note text, "
                    "created_at timestamp default (datetime('now','localtime')))")
        if not con.execute("select 1 from run_guard where note like 'historic%'").fetchone():
            for rid, rd, out in con.execute("select t.run_id, r.run_date, t.output_json from manual_ai_tasks t join analysis_runs r on r.id=t.run_id "
                                            "where t.task_type='pipeline_scoring' and t.status='applied' and r.run_date>='2026-10-27'").fetchall():
                for ph in ("scored", "phase_b"):
                    con.execute("insert into run_guard(run_id, run_date, phase, config_hash, scoring_hash, forced, note) values (?,?,?,?,?,0,?)",
                                (rid, rd, ph, "historic", _hash(out), "historic backfill p6"))
        print("run_guard:", con.execute("select run_id, phase, scoring_hash from run_guard order by id").fetchall())


if __name__ == "__main__":
    main()