"""只读：比对 legacy/data/positions.json（持仓唯一真源）与 DB positions 镜像。

python scripts/audit_positions_consistency.py   （backend 目录运行；DB 以 mode=ro 打开，不写任何文件）
退出码：0 一致；1 有差异。
"""
import json, os, sqlite3, sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(HERE, "data", "daily_report.db")
JS = os.path.join(HERE, "legacy", "data", "positions.json")
FIELDS = ["code", "name", "status", "entry_date", "entry_price", "exit_date", "exit_price", "stop_loss",
          "target_price", "realized_pnl", "simple_exit_pnl", "exit_reason", "exit_reason_category",
          "actual_trading_days"]


def _same(a, b):
    try:
        return abs(float(a) - float(b)) < 1e-6
    except (TypeError, ValueError):
        return str(a or "") == str(b or "")


def main():
    with open(JS, encoding="utf-8") as f:
        data = json.load(f)
    c = sqlite3.connect("file:%s?mode=ro" % DB.replace("\\", "/"), uri=True)
    c.row_factory = sqlite3.Row
    db = {r["id"]: dict(r) for r in c.execute("SELECT * FROM positions")}
    js = {}
    for bucket in ("open", "closed"):
        for p in data.get(bucket, []):
            js[p["id"]] = dict(p, status=p.get("status") or bucket)
    only_js, only_db = sorted(set(js) - set(db)), sorted(set(db) - set(js))
    diffs = []
    for k in sorted(set(js) & set(db)):
        for f in FIELDS:
            if f in js[k] or f in db[k]:
                if not _same(js[k].get(f), db[k].get(f)):
                    diffs.append((k, f, js[k].get(f), db[k].get(f)))
    print(f"json={len(js)} db={len(db)} only_json={len(only_js)} only_db={len(only_db)} field_diffs={len(diffs)}")
    for x in (only_js[:10] + only_db[:10]):
        print("  missing:", x)
    for d in diffs[:20]:
        print("  diff:", d)
    return 0 if not (only_js or only_db or diffs) else 1


if __name__ == "__main__":
    sys.exit(main())
