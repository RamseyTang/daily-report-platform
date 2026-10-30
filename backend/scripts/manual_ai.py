"""手动 AI 通道命令行（backend 目录运行，零付费 API 调用）。

  python scripts/manual_ai.py list                         列出待处理任务
  python scripts/manual_ai.py dump TASK_ID [OUT.json]      导出任务输入（默认 manual_io/task_<id>_input.json）
  python scripts/manual_ai.py check TASK_ID RESULT.json    只校验结果文件，不写库
  python scripts/manual_ai.py submit TASK_ID RESULT.json   校验 + 提交 + 应用（推送钉钉；--no-push 关闭）
  python scripts/manual_ai.py new-run [--from-run N]       用已有新闻缓存新建 run，生成打分任务（不联网采集）
  python scripts/manual_ai.py continue RUN_ID              打分应用后继续 Phase B（行情+量化TopN，模拟盘；完成后推送日报）
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
# 钉钉推送由 backend/.env 的 DRP_NOTIFICATIONS_ENABLED=1 控制（2026-10-31 用户批准开启）；
# 临时不推送：命令后加 --no-push，或运行前设置环境变量 DRP_NOTIFICATIONS_ENABLED=0
NO_PUSH = "--no-push" in sys.argv
if NO_PUSH:
    sys.argv.remove("--no-push")
    os.environ["DRP_NOTIFICATIONS_ENABLED"] = "0"
os.environ.pop("DRP_PAID_LLM_ENABLED", None)        # 本工具永不调用付费 LLM

from app.utils.legacy_bridge import init_legacy_path  # noqa: E402
init_legacy_path()
from app.database import SessionLocal  # noqa: E402
from app.models.manual_ai import ManualAITask  # noqa: E402
from app.models.analysis import AnalysisRun  # noqa: E402

ACTIVE = ("pending", "submitted", "failed")
IO_DIR = os.path.join(HERE, "manual_io")


def _sources_for(db, task):
    from app.services.pipeline.cache import StageCache, _stage_cache_path
    return StageCache(_stage_cache_path(task.run_id)).get("raw_news", []) or []


def cmd_list(db):
    rows = db.query(ManualAITask).filter(ManualAITask.status.in_(ACTIVE)).order_by(ManualAITask.id).all()
    if not rows:
        print("没有待处理任务")
    for t in rows:
        size = len(t.input_json or "")
        print(f"task {t.id}  type={t.task_type}  run={t.run_id}  status={t.status}  input={size/1024:.0f}KB  created={t.created_at}")


def cmd_dump(db, task_id, out=None):
    t = db.get(ManualAITask, int(task_id))
    if not t:
        sys.exit("任务不存在")
    os.makedirs(IO_DIR, exist_ok=True)
    out = out or os.path.join(IO_DIR, f"task_{t.id}_input.json")
    data = json.loads(t.input_json or "{}")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print(f"已导出 {out}（{os.path.getsize(out)/1024:.0f}KB，news={len(data.get('news') or [])} 条，lean={bool(data.get('lean'))}）")


def _load_result(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def cmd_check(db, task_id, path, quiet=False):
    t = db.get(ManualAITask, int(task_id))
    if not t:
        sys.exit("任务不存在")
    output = _load_result(path)
    if t.task_type == "pipeline_scoring":
        from app.services.manual_ai_lean import expand_lean_output
        sources = _sources_for(db, t)
        full = expand_lean_output(output, sources)
        items = full.get("items") if isinstance(full, dict) else full
        hi = sum(1 for r in items if isinstance(r.get("score"), (int, float)) and r["score"] >= 8)
        if not quiet:
            print(f"校验通过：覆盖 {len(items)}/{len(sources)} 条，>=8 分 {hi} 条")
    elif not quiet:
        print("非打分任务：仅做 JSON 解析校验，提交时由系统完整校验")
    return output


def cmd_submit(db, task_id, path):
    from app.services.manual_ai_service import submit_task, apply_task
    output = cmd_check(db, task_id, path)
    submit_task(db, int(task_id), output)
    result = apply_task(db, int(task_id), push_dingtalk=not NO_PUSH)
    brief = {k: result.get(k) for k in ("run_id", "status", "phase", "total_news", "high_value", "mid_value")} if isinstance(result, dict) else result
    print("已应用：", json.dumps(brief, ensure_ascii=False, default=str))


def _config_overrides(db):
    from app.services.config_service import (get_ai_config_dict, get_news_config_dict, get_api_keys_dict,
                                             get_scoring_config_dict, get_notification_config_dict)
    return {"ai": get_ai_config_dict(db), "news_sources": get_news_config_dict(db), "api_keys": get_api_keys_dict(db),
            "scoring": get_scoring_config_dict(db), "notification": get_notification_config_dict(db)}


def cmd_new_run(db, from_run=None):
    from sqlalchemy import func
    from app.config import settings
    from app.services.config_service import get_scoring_config_dict
    from app.services.pipeline.cache import StageCache, _stage_cache_path
    from app.services.pipeline_service import run_full_pipeline
    from app.utils.time_utils import local_today
    if from_run is None:
        from_run = db.query(func.max(AnalysisRun.id)).scalar()
    src = StageCache(_stage_cache_path(int(from_run)))
    raw = src.get("raw_news")
    if not raw:
        sys.exit(f"run {from_run} 的阶段缓存没有 raw_news，无法离线新建")
    scoring = get_scoring_config_dict(db)
    run = AnalysisRun(id=int(db.query(func.max(AnalysisRun.id)).scalar() or 0) + 1, run_date=local_today(),
                      status="pending", trigger="manual_cli", strategy_version=settings.STRATEGY_VERSION,
                      high_value_threshold=scoring.get("high_value_threshold"),
                      mid_value_threshold=scoring.get("mid_value_threshold"))
    db.add(run)
    db.commit()
    dst = StageCache(_stage_cache_path(run.id))
    for key in ("raw_news", "raw_news_collected_at", "raw_news_window_start", "raw_news_window_end", "news_source_health"):
        if src.get(key) is not None:
            dst.set(key, src.get(key))
    print(f"新建 run {run.id}（新闻取自 run {from_run} 缓存 {len(raw)} 条），执行 Phase A ...")
    res = run_full_pipeline(db, run.id, _config_overrides(db), pause_after_phase_a=True)
    print("结果：", json.dumps(res, ensure_ascii=False, default=str)[:400])


def cmd_continue(db, run_id):
    from app.services.pipeline_service import run_full_pipeline
    run = db.get(AnalysisRun, int(run_id))
    if not run or run.status != "paused":
        sys.exit(f"run {run_id} 不是 paused 状态（当前 {run.status if run else '不存在'}），请先提交打分结果")
    run.status = "running"
    run.error_msg = None
    run.trigger = (run.trigger or "manual") + "+phase_b"
    db.commit()
    res = run_full_pipeline(db, run.id, _config_overrides(db), pause_after_phase_a=False)
    print("结果：", json.dumps(res, ensure_ascii=False, default=str)[:600])


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return
    db = SessionLocal()
    try:
        cmd, args = argv[0], argv[1:]
        if cmd == "list":
            cmd_list(db)
        elif cmd == "dump":
            cmd_dump(db, *args)
        elif cmd == "check":
            cmd_check(db, *args)
        elif cmd == "submit":
            cmd_submit(db, *args)
        elif cmd == "new-run":
            cmd_new_run(db, int(args[1]) if len(args) > 1 and args[0] == "--from-run" else None)
        elif cmd == "continue":
            cmd_continue(db, *args)
        else:
            print(__doc__)
    finally:
        db.close()


if __name__ == "__main__":
    main(sys.argv[1:])
