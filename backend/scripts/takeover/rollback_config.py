import sqlite3, sys
db = sys.argv[1] if len(sys.argv) > 1 else r"backend\data\daily_report.db"
c = sqlite3.connect(db)
with c:
    for k, v in c.execute("select key, value from _takeover_config_backup where saved_at=(select min(saved_at) from _takeover_config_backup)").fetchall():
        if v is None: c.execute("delete from system_config where key=?", (k,))
        else: c.execute("update system_config set value=? where key=?", (v, k))
print("config restored (runs stay cancelled; restore DB backup to undo that)")
