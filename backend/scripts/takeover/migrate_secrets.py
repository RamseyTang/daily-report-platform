"""把 system_config 中的明文密钥迁到 backend/.env，然后清空 DB 值。只打印键名/长度/布尔值。
用法（项目根目录）: backend\\.venv\\Scripts\\python.exe backend\\scripts\\takeover\\migrate_secrets.py [--apply]"""
import datetime, json, os, re, shutil, sqlite3, sys
BACKEND = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BACKEND)
from app.services.env_secrets import SECRET_ENV_MAP  # noqa: E402
DB = os.path.join(BACKEND, "data", "daily_report.db")
ENV = os.path.join(BACKEND, ".env")
APPLY = "--apply" in sys.argv
SECRETISH = re.compile(r"(token|secret|password|webhook|api_key|apikey|_key$)", re.I)

con = sqlite3.connect(DB)
rows = {k: v for k, v in con.execute("select key, value from system_config")}
extra = [k for k in rows if SECRETISH.search(k.split(".")[-1]) and k not in SECRET_ENV_MAP]
print("额外疑似密钥键（未自动迁移，请人工确认）:", extra or "无")
plan = {}
for key, env in SECRET_ENV_MAP.items():
    if key not in rows:
        continue
    try:
        val = json.loads(rows[key])
    except Exception:
        val = rows[key]
    val = "" if val is None else str(val)
    plan[key] = (env, val)
    print(f"{key} -> {env}: db_len={len(val)}")
if not APPLY:
    print("预演结束（加 --apply 执行）")
    sys.exit(0)

ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
bdir = os.path.join(os.path.dirname(os.path.dirname(BACKEND)), "backups", ts + "_secrets")
os.makedirs(bdir, exist_ok=True)
dst = sqlite3.connect(os.path.join(bdir, "daily_report.db"))
con.backup(dst)
assert dst.execute("pragma quick_check").fetchone()[0] == "ok"
dst.close()
if os.path.exists(ENV):
    shutil.copy2(ENV, os.path.join(bdir, ".env.bak"))
sec = sqlite3.connect(os.path.join(bdir, "secret_rows.sqlite"))
sec.execute("create table secret_rows(key text primary key, value text)")
sec.executemany("insert into secret_rows values(?,?)", [(k, rows[k]) for k in plan])
sec.commit(); sec.close()
print("备份目录:", bdir)

lines = open(ENV, encoding="utf-8").read().splitlines() if os.path.exists(ENV) else []
def quote(v):
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "\\n") + '"'
for key, (env, val) in plan.items():
    if not val:
        continue
    lines = [l for l in lines if not re.match(rf"\s*{env}\s*=", l)]
    lines.append(f"{env}={quote(val)}")
with open(ENV, "w", encoding="utf-8", newline="\n") as f:
    f.write("\n".join(lines) + "\n")

from dotenv import dotenv_values  # noqa: E402
loaded = dotenv_values(ENV)
ok_all = True
for key, (env, val) in plan.items():
    if not val:
        print(f"{env}: DB 为空，跳过；.env 中存在={bool(loaded.get(env))}")
        continue
    same = loaded.get(env) == val.replace("\r", "")
    ok_all &= same
    print(f"{env}: 写入且读回一致={same} len={len(loaded.get(env) or '')}")
if not ok_all:
    sys.exit("读回不一致，未清空数据库（.env 已写，可从备份恢复）")
for key in plan:
    con.execute("update system_config set value=? where key=?", (json.dumps(""), key))
con.commit()
print("已清空数据库中的密钥值:", list(plan))
