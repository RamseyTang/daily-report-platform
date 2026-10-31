"""只读：列出后端路由中前端（frontend/src）未引用的路径。backend 目录运行。"""
import os, re
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
API, FE = os.path.join(HERE, "app", "api"), os.path.join(os.path.dirname(HERE), "frontend", "src")
fe = ""
for root, _, files in os.walk(FE):
    for f in files:
        if f.endswith((".ts", ".vue")):
            fe += open(os.path.join(root, f), encoding="utf-8").read()
fe_norm = re.sub(r"\$\{[^}]+\}", "{}", fe)
unused = []
for f in sorted(os.listdir(API)):
    if not f.endswith(".py"):
        continue
    s = open(os.path.join(API, f), encoding="utf-8").read()
    m = re.search(r'prefix=\s*"([^"]+)"', s)
    prefix = (m.group(1) if m else "").replace("/api", "", 1)
    for meth, path in re.findall(r'@router\.(get|post|put|delete|patch)\(\s*[\'"]([^\'"]*)[\'"]', s):
        full = re.sub(r"\{[^}]+\}", "{}", prefix + path)
        probe = full.rstrip("/") or full
        if probe and probe not in fe_norm:
            unused.append(f"{meth.upper():6} /api{prefix}{path}  ({f})")
print(f"frontend 未引用的后端路由：{len(unused)}")
print("\n".join(unused))
