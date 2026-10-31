"""p6：Phase B 运行守卫——记录每个 run 的配置哈希与打分结果哈希，防止
(1) 打分后配置被改动仍继续 Phase B（结果与提交时的规则不一致）；
(2) 同一交易日把同一份打分结果反复提交/反复跑 Phase B（如 2026-10-30 run 166-170）。
表 run_guard 只追加，不删改。--force 时仍记录，并带上原因。
"""
from __future__ import annotations

import hashlib
import json
from typing import List, Optional

from sqlalchemy import text

CONFIG_PREFIXES = ("strategy.", "scoring.", "admission.", "manual_ai.", "news.prefilter", "trading.")


def ensure_table(db) -> None:
    db.execute(text(
        "create table if not exists run_guard (id integer primary key autoincrement, run_id integer, run_date varchar(10), "
        "phase varchar(20), config_hash varchar(64), scoring_hash varchar(64), forced integer default 0, note text, "
        "created_at timestamp default (datetime('now','localtime')))"))
    db.commit()


def config_hash(db) -> str:
    rows = db.execute(text("select key, value from system_config order by key")).fetchall()
    keep = {k: v for k, v in rows if str(k).startswith(CONFIG_PREFIXES)}
    return hashlib.sha256(json.dumps(keep, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


def output_hash(output) -> str:
    if isinstance(output, str):
        try:
            output = json.loads(output)
        except ValueError:
            return hashlib.sha256(output.encode()).hexdigest()[:16]
    if isinstance(output, dict):
        output = {k: v for k, v in output.items() if not str(k).startswith("_")}
    return hashlib.sha256(json.dumps(output, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


def scoring_hash(db, run_id: int) -> Optional[str]:
    row = db.execute(text("select output_json from manual_ai_tasks where run_id=:r and task_type='pipeline_scoring' "
                          "and status='applied' order by id desc limit 1"), {"r": int(run_id)}).fetchone()
    return output_hash(row[0]) if row and row[0] else None


def record(db, run_id: int, run_date: str, phase: str, cfg: str, sc: Optional[str], forced: bool = False, note: str = "") -> None:
    ensure_table(db)
    db.execute(text("insert into run_guard(run_id, run_date, phase, config_hash, scoring_hash, forced, note) "
                    "values (:r, :d, :p, :c, :s, :f, :n)"),
               {"r": int(run_id), "d": str(run_date or "")[:10], "p": phase, "c": cfg, "s": sc, "f": int(bool(forced)), "n": note})
    db.commit()


def duplicate_scoring(db, run_id: int, run_date: str, sc: Optional[str], phase: str) -> List[int]:
    """同一交易日、同一打分哈希、其他 run 已经到过 phase 的 run_id 列表。"""
    if not sc:
        return []
    ensure_table(db)
    rows = db.execute(text("select distinct run_id from run_guard where run_date=:d and scoring_hash=:s and phase=:p and run_id<>:r"),
                      {"d": str(run_date or "")[:10], "s": sc, "p": phase, "r": int(run_id)}).fetchall()
    return [int(r[0]) for r in rows]


def scored_config_hash(db, run_id: int) -> Optional[str]:
    ensure_table(db)
    row = db.execute(text("select config_hash from run_guard where run_id=:r and phase='scored' order by id desc limit 1"),
                     {"r": int(run_id)}).fetchone()
    return row[0] if row else None


def continue_problems(db, run) -> List[str]:
    probs = []
    sc = scoring_hash(db, run.id)
    dup = duplicate_scoring(db, run.id, str(run.run_date), sc, "phase_b")
    if dup:
        probs.append(f"同一交易日 {run.run_date} 已用完全相同的打分结果跑过 Phase B：run {dup}")
    before = scored_config_hash(db, run.id)
    now = config_hash(db)
    if before and before != "historic" and before != now:
        probs.append(f"提交打分后策略/打分配置已变更（{before} -> {now}），Phase B 将按新配置执行")
    return probs