r"""核验供应链地图里的代码/名称（只读）：对照 stock_klines 最新名称与离线行业表，打印问题并可选择剔除未知代码。
用法（backend 目录）：.venv\Scripts\python.exe scripts/verify_supply_chain.py [--fix]
--fix 会把 DB 中不存在的代码从 chains.yaml 中删掉（名称不符只报告，按 DB 名称改写）。"""
import glob, json, os, re, sqlite3, sys
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
YAML = os.path.join(HERE, "data", "supply_chain", "chains.yaml")
con = sqlite3.connect(f"file:{os.path.join(HERE, 'data', 'daily_report.db')}?mode=ro", uri=True)
db_names = dict(con.execute("select code, name from stock_klines where is_active=1 and date>='2026-10-01' group by code"))
ind_files = sorted(glob.glob(os.path.join(HERE, "legacy", "data", "industries_*.json")))
ind = json.load(open(ind_files[-1], encoding="utf-8")) if ind_files else {}
text = open(YAML, encoding="utf-8-sig").read()
bad, renamed, rows = [], [], []
for code, name in re.findall(r'"([036]\d{5}) ([^"]+)"', text):
    dbn = db_names.get(code)
    if not dbn:
        bad.append((code, name))
    elif dbn.replace(" ", "") != name:
        renamed.append((code, name, dbn))
    rows.append((code, name, dbn, ind.get(code, "")))
for code, name, dbn, i in rows:
    print(f"{code} {name:8} db={dbn} 行业={i}")
print("UNKNOWN", bad)
print("NAME_MISMATCH", renamed)
if "--fix" in sys.argv:
    for code, name in bad:
        text = re.sub(rf',?\s*"{code} {re.escape(name)}"', "", text)
    for code, name, dbn in renamed:
        text = text.replace(f'"{code} {name}"', f'"{code} {dbn.replace(" ", "")}"')
    text = text.replace('[, ', '[')
    open(YAML, "w", encoding="utf-8", newline="").write(text)
    print("fixed")
