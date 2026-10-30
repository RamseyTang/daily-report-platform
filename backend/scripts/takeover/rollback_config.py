"""回滚 system_config。

默认（无参数）：恢复接管前最早一次备份（旧行为，保持兼容）。
--tag p3：只回滚带 #p3 后缀的那一批（2026-10-30 顺势回撤策略）：备份值为 NULL 的键删除，否则写回原值。
用法（项目根目录）：backend\.venv\Scripts\python.exe backend\scripts\takeover\rollback_config.py [db] [--tag p3]
"""
import sqlite3, sys

args = [a for a in sys.argv[1:] if not a.startswith("--")]
tag = sys.argv[sys.argv.index("--tag") + 1] if "--tag" in sys.argv else None
if tag:
    args = [a for a in args if a != tag]
db = args[0] if args else r"backend\data\daily_report.db"
c = sqlite3.connect(db)
with c:
    if tag:
        rows = c.execute("select key, value from _takeover_config_backup where key like ?", (f"%#{tag}",)).fetchall()
        for k, v in rows:
            base = k[: -len(f"#{tag}")]
            if v is None:
                c.execute("delete from system_config where key=?", (base,))
            elif c.execute("update system_config set value=? where key=?", (v, base)).rowcount == 0:
                c.execute("insert into system_config(key, value, category, description) values (?, ?, 'strategy', 'restored')", (base, v))
        print(f"config #{tag} restored: {len(rows)} keys")
    else:
        for k, v in c.execute("select key, value from _takeover_config_backup where saved_at=(select min(saved_at) from _takeover_config_backup)").fetchall():
            if v is None: c.execute("delete from system_config where key=?", (k,))
            else: c.execute("update system_config set value=? where key=?", (v, k))
        print("config restored (runs stay cancelled; restore DB backup to undo that)")
