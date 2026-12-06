"""手动 AI 通道命令行（backend 目录运行，零付费 API 调用）。

  python scripts/manual_ai.py list                          列出待处理任务
  python scripts/manual_ai.py dump TASK_ID [OUT.json]       导出任务输入（含五维评分规则 rubric；默认 manual_io/task_<id>_input.json）
  python scripts/manual_ai.py check TASK_ID RESULT.json     严格校验（不写库）：真实覆盖率、缺理由、缺情绪、模板化理由、分数扎堆；
                                                            不通过时退出码 2
  python scripts/manual_ai.py submit TASK_ID RESULT.json [--force "原因"]
                                                            严格校验 + 提交 + 应用（推送钉钉；--no-push 关闭）。
                                                            校验不通过或同日重复提交同一结果时拒绝，--force 必须写原因（记入 manual_io/force_log.jsonl）
  python scripts/manual_ai.py new-run [--from-run N]        用已有新闻缓存新建 run（优先用预筛前全集 raw_news_full），生成打分任务
  python scripts/manual_ai.py new-run --from-collect-only   显式复用手动采集缓存，缺失时拒绝重采
  python scripts/manual_ai.py continue RUN_ID [--force "原因"]
  python scripts/manual_ai.py phase-c [YYYY-MM-DD]   # idempotent create phase_c manual task (also auto after Phase B)
                                                            打分应用后继续 Phase B。若同日已用同一打分结果跑过 Phase B、或打分后配置变更，
                                                            需要 --force "原因"
  python scripts/manual_ai.py preopen [--no-push] [--force "原因"]
                                                            交易日盘前政策打分：采集自上次窗口末，生成 must_score 任务（政策+持仓/自选/待买）。
                                                            submit 后按上一交易日收盘做同规则推荐入库（preopen_recs），不占收盘 scored/phase_b；钉钉列出新推荐。排练务必 --no-push。
规则见 docs/MANUAL_AI.md（p6 严格打分流程）。
"""
import json
from pathlib import Path
import os
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
# 钉钉推送由 backend/.env 的 DRP_NOTIFICATIONS_ENABLED=1 控制（2026-10-31 用户批准开启）
# 临时不推送：命令后加 --no-push，或运行前设置环境变量 DRP_NOTIFICATIONS_ENABLED=0
NO_PUSH = "--no-push" in sys.argv
if NO_PUSH:
    sys.argv.remove("--no-push")
    os.environ["DRP_NOTIFICATIONS_ENABLED"] = "0"
FORCE = None
if "--force" in sys.argv:
    _k = sys.argv.index("--force")
    FORCE = (sys.argv[_k + 1] if _k + 1 < len(sys.argv) else "").strip()
    del sys.argv[_k:_k + 2]
    if not FORCE or FORCE.startswith("--"):
        sys.exit("--force 必须写明原因，例如 --force \"新闻源故障，仅部分条目可审阅\"")
os.environ.pop("DRP_PAID_LLM_ENABLED", None)        # 本工具永不调用付费 LLM

from app.utils.legacy_bridge import init_legacy_path  # noqa: E402
init_legacy_path()
from app.database import SessionLocal  # noqa: E402
# 2026-10-31 p7 A3：CLI 跑 pipeline 时也挂 DB 日志 handler，否则 run 在 task_logs 中 0 行
from app.utils.log_handler import setup_logging  # noqa: E402
setup_logging(SessionLocal)
from app.models.manual_ai import ManualAITask  # noqa: E402
from app.models.analysis import AnalysisRun  # noqa: E402

ACTIVE = ("pending", "submitted", "failed")
IO_DIR = os.path.join(HERE, "manual_io")


def _sources_for(db, task):
    from app.services.pipeline.cache import StageCache, _stage_cache_path
    src = StageCache(_stage_cache_path(task.run_id)).get("raw_news", []) or []
    if not src:   # 阶段缓存已清理时退回任务输入里的标题
        data = json.loads(task.input_json or "{}")
        src = [{"title": n.get("t")} for n in (data.get("news") or [])]
    return src


def _log_force(action, ident, problems):
    os.makedirs(IO_DIR, exist_ok=True)
    with open(os.path.join(IO_DIR, "force_log.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "action": action, "id": ident,
                            "reason": FORCE, "problems": problems}, ensure_ascii=False) + "\n")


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
    if t.task_type == "pipeline_scoring" and data.get("lean"):
        from app.services.manual_ai_lean import RUBRIC, LEAN_SCHEMA
        data["rubric"] = RUBRIC                # 旧任务也带上当前规则
        data["output_schema"] = LEAN_SCHEMA
        from app.services.manual_ai_lean import must_score_indices, load_focus_stocks
        must = must_score_indices(_sources_for(db, t), load_focus_stocks(db))
        data["must_score"] = [{"i": i, "why": w} for i, w in sorted(must.items())]
        try:
            from app.services.policy_beneficiary import enrich_dump_news_row
            data["news"] = [enrich_dump_news_row(r) for r in (data.get("news") or [])]
        except Exception:
            pass
    with open(out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print(f"已导出 {out}（{os.path.getsize(out)/1024:.0f}KB，news={len(data.get('news') or [])} 条，lean={bool(data.get('lean'))}）")
    print(f"要求：must_score 中 {len(data.get('must_score') or [])} 条必须逐条打分（含政策must_keep；禁止 default 静默兜底；s/snt/b 必填）；其余例行可用 default_score（≤4，中性）；政策类可填 bsec；snt 只能是 利好/利空/中性/风险。")


def _load_result(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def cmd_check(db, task_id, path, quiet=False):
    """返回 (output, report)。report 为 None 表示非打分任务。"""
    t = db.get(ManualAITask, int(task_id))
    if not t:
        sys.exit("任务不存在")
    output = _load_result(path)
    if t.task_type != "pipeline_scoring":
        if not quiet:
            print("非打分任务：仅做 JSON 解析校验，提交时由系统完整校验")
        return output, None
    from app.services.manual_ai_lean import expand_lean_output, audit_scoring
    sources = _sources_for(db, t)
    expand_lean_output(json.loads(json.dumps(output)), sources)     # 格式/序号/分数/情绪标签/兜底分上限
    from app.services.manual_ai_lean import load_focus_stocks
    rep = audit_scoring(output, sources, load_focus_stocks(db))
    print(f"真实显式覆盖 {rep['explicit']}/{rep['total']}（{rep['coverage']:.1%}），兜底 {rep['defaulted']} 条；必须打分 {rep['must']} 条，缺 {len(rep['must_missing'])} 条；缺理由 {rep['empty_reason']}；缺情绪 {rep['missing_sentiment']}；"
          f"模板化 {rep['boilerplate']}；复制标题 {rep['title_copy']}；>=8 分 {rep['high']}；6.5-8 分 {rep['mid']}")
    print(f"分数分布 {rep['score_hist']}")
    print(f"情绪分布 {rep['sentiment_hist']}")
    for w in rep["warnings"]:
        print("提醒：" + w)
    if rep["ok"]:
        print("校验通过")
    else:
        for p in rep["problems"]:
            print("不通过：" + p)
        # Persist alert so the run's task_logs surface silent-default / missing must_score
        if rep.get("must_missing"):
            try:
                from app.models.task_log import TaskLog
                from app.utils.time_utils import local_now
                msg = ("must_score/must_keep 缺显式打分（禁止 default 静默兜底）："
                       + ",".join(str(i) for i in rep["must_missing"][:30]))
                db.add(TaskLog(run_id=t.run_id, timestamp=local_now(), level="WARNING",
                               module="manual_ai.check", message=msg))
                db.commit()
                print("已写入 task_logs WARNING")
            except Exception as e:
                print(f"写入 task_logs 失败: {e}")
    return output, rep


def _is_preopen_task(db, t) -> bool:
    if not t:
        return False
    try:
        data = json.loads(t.input_json or "{}")
        if data.get("mode") == "preopen":
            return True
        ref = json.loads(t.input_ref or "{}") if isinstance(t.input_ref, str) else (t.input_ref or {})
        if isinstance(ref, dict) and ref.get("mode") == "preopen":
            return True
    except Exception:
        pass
    run = db.get(AnalysisRun, t.run_id) if t.run_id else None
    return bool(run and "preopen" in str(run.trigger or ""))


def cmd_submit(db, task_id, path):
    from app.services.manual_ai_service import submit_task, apply_task
    from app.services import run_guard as rg
    output, rep = cmd_check(db, task_id, path)
    t = db.get(ManualAITask, int(task_id))
    problems = list(rep["problems"]) if rep else []
    run = db.get(AnalysisRun, t.run_id) if t and t.run_id else None
    sc = rg.output_hash(output)
    preopen = _is_preopen_task(db, t)
    if rep is not None and run is not None and not preopen:
        dup = rg.duplicate_scoring(db, run.id, str(run.run_date), sc, "scored")
        if dup:
            problems.append(f"同一交易日 {run.run_date} 已提交过完全相同的打分结果：run {dup}")
    if problems:
        if not FORCE:
            print("拒绝提交。如确需提交，请加 --force \"原因\"（会记录在 manual_io/force_log.jsonl 与日志）")
            sys.exit(2)
        _log_force("submit", int(task_id), problems)
        if isinstance(output, dict):
            output["_force_reason"] = FORCE
    submit_task(db, int(task_id), output)
    # Preopen scoring never triggers Phase-B DingTalk; push is handled below.
    result = apply_task(db, int(task_id), push_dingtalk=False if preopen else (not NO_PUSH))
    if rep is not None and run is not None:
        if preopen:
            from app.services.manual_ai_preopen import (
                record_preopen_guard, build_preopen_dingtalk, push_preopen_dingtalk,
                run_preopen_pool_update,
            )
            record_preopen_guard(db, run, sc, bool(FORCE and problems), FORCE or "preopen")
            pool = {}
            try:
                pool = run_preopen_pool_update(
                    db, run, force=bool(FORCE), force_reason=FORCE or "preopen_recs",
                )
                brief_recs = [
                    {"code": r.get("code"), "name": r.get("name"), "buy_price": r.get("buy_price"),
                     "valid_until": r.get("valid_until"),
                     "stop_loss": r.get("stop_loss") or r.get("hard_stop_loss")}
                    for r in (pool.get("accepted") or [])
                ]
                print("盘前推荐入库：", json.dumps({
                    "market_data_date": pool.get("market_data_date"),
                    "accepted_count": pool.get("accepted_count"),
                    "accepted": brief_recs,
                    "admission_stats": pool.get("admission_stats"),
                    "refresh": pool.get("refresh"),
                    "prior_close_only": True,
                    "guard_phase": pool.get("guard_phase"),
                }, ensure_ascii=False, default=str))
                dump_recs = Path(IO_DIR) / f"preopen_recs_{run.id}.json"
                os.makedirs(IO_DIR, exist_ok=True)
                dump_recs.write_text(json.dumps(pool, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
                print(f"已写推荐 dump {dump_recs}")
            except Exception as e:
                print(f"盘前推荐入库失败（打分已保存，不阻断）: {e}")
                pool = {}
            # Build push from stage cache analyzed_news + new recommendations
            try:
                from app.services.pipeline.cache import StageCache, _stage_cache_path
                analyzed = StageCache(_stage_cache_path(run.id)).get("analyzed_news", []) or []
                market_view = ""
                if isinstance(output, dict):
                    market_view = str(output.get("market_view") or output.get("md") or "")
                if pool.get("market_view"):
                    market_view = (market_view + "；" if market_view else "") + str(pool.get("market_view"))
                title, body = build_preopen_dingtalk(
                    analyzed,
                    market_view=market_view,
                    recommendations=pool.get("accepted") or [],
                    market_data_date=str(pool.get("market_data_date") or ""),
                )
                push_res = push_preopen_dingtalk(title, body, enabled=not NO_PUSH)
                print("盘前推送：", json.dumps({k: push_res.get(k) for k in ("pushed", "reason", "title")}, ensure_ascii=False))
                if NO_PUSH:
                    preview = Path(IO_DIR) / f"preopen_push_preview_{run.id}.md"
                    os.makedirs(IO_DIR, exist_ok=True)
                    preview.write_text(f"# {title}\n\n{body}\n", encoding="utf-8")
                    print(f"已写预览 {preview}")
            except Exception as e:
                print(f"盘前推送构建失败: {e}")
            # Preopen done — do not record post-close scored/phase_b; continue stays separate
            run.status = "completed"
            run.completed_at = run.completed_at or __import__("app.utils.time_utils", fromlist=["local_now"]).local_now()
            db.commit()
        else:
            rg.record(db, run.id, str(run.run_date), "scored", rg.config_hash(db), sc, bool(FORCE and problems), FORCE or "")
    brief = {k: result.get(k) for k in ("run_id", "status", "phase", "total_news", "high_value", "mid_value")} if isinstance(result, dict) else result
    print("已应用：", json.dumps(brief, ensure_ascii=False, default=str))


def _config_overrides(db):
    from app.services.config_service import (get_ai_config_dict, get_news_config_dict, get_api_keys_dict,
                                             get_scoring_config_dict, get_notification_config_dict)
    return {"ai": get_ai_config_dict(db), "news_sources": get_news_config_dict(db), "api_keys": get_api_keys_dict(db),
            "scoring": get_scoring_config_dict(db), "notification": get_notification_config_dict(db)}


def cmd_new_run(db, from_run=None, *, from_collect_only=False):
    from sqlalchemy import func
    from app.config import settings
    from app.services.config_service import get_scoring_config_dict
    from app.services.pipeline.cache import StageCache, _stage_cache_path
    from app.services.pipeline_service import run_full_pipeline
    from app.utils.time_utils import local_today
    if from_collect_only:
        if from_run is not None:
            raise ValueError('--from-run 与 --from-collect-only 不能同时使用')
        from app.services.pipeline.cache import read_collect_only_cache
        src = read_collect_only_cache()
    else:
        if from_run is None:
            from_run = db.query(func.max(AnalysisRun.id)).scalar()
        src = StageCache(_stage_cache_path(int(from_run)))
    raw = src.get("raw_news_full") or src.get("raw_news")     # p6：优先预筛前全集，避免二次预筛丢新闻
    if not raw:
        sys.exit(f"run {from_run} 的阶段缓存没有 raw_news，无法离线新建")
    if not src.get("raw_news_full"):
        print(f"注意：run {from_run} 缓存只有预筛后的 raw_news（{len(raw)} 条），预筛前被丢弃的新闻无法恢复")
    scoring = get_scoring_config_dict(db)
    run = AnalysisRun(id=int(db.query(func.max(AnalysisRun.id)).scalar() or 0) + 1, run_date=local_today(),
                      status="pending", trigger="manual_cli", strategy_version=settings.STRATEGY_VERSION,
                      high_value_threshold=scoring.get("high_value_threshold"),
                      mid_value_threshold=scoring.get("mid_value_threshold"))
    if from_collect_only and os.path.exists(_stage_cache_path(run.id)):
        raise ValueError('新 run 缓存路径已存在，拒绝覆盖')
    db.add(run)
    db.commit()
    dst = StageCache(_stage_cache_path(run.id))
    dst.set("raw_news", raw)
    for key in ("raw_news_collected_at", "raw_news_window_start", "raw_news_window_end", "news_source_health"):
        if src.get(key) is not None:
            dst.set(key, src.get(key))
    source_label = 'collect-only' if from_collect_only else f'run {from_run}'
    print(f"新建 run {run.id}（新闻取自 {source_label} 缓存 {len(raw)} 条），执行 Phase A ...")
    options = {'require_cached_news': True} if from_collect_only else {}
    res = run_full_pipeline(db, run.id, _config_overrides(db), pause_after_phase_a=True, **options)
    print("结果：", json.dumps(res, ensure_ascii=False, default=str)[:400])


def cmd_continue(db, run_id):
    from app.services.pipeline_service import run_full_pipeline
    from app.services import run_guard as rg
    run = db.get(AnalysisRun, int(run_id))
    if not run or run.status != "paused":
        sys.exit(f"run {run_id} 不是 paused 状态（当前 {run.status if run else '不存在'}），请先提交打分结果")
    problems = rg.continue_problems(db, run)
    if problems:
        for p in problems:
            print("阻止：" + p)
        if not FORCE:
            print("如确需继续，请加 --force \"原因\"")
            sys.exit(2)
        _log_force("continue", int(run_id), problems)
    rg.record(db, run.id, str(run.run_date), "phase_b", rg.config_hash(db), rg.scoring_hash(db, run.id),
              bool(FORCE and problems), FORCE or "")
    run.status = "running"
    run.error_msg = None
    run.trigger = (run.trigger or "manual") + "+phase_b"
    db.commit()
    res = run_full_pipeline(db, run.id, _config_overrides(db), pause_after_phase_a=False)
    print("结果：", json.dumps(res, ensure_ascii=False, default=str)[:600])

    # Afternoon post-close: queue Phase C retrospect when Phase B finished.
    try:
        from app.services.manual_ai_service import ensure_post_close_phase_c_task
        from app.utils.trading_dates import market_snapshot_date_for_run
        db.refresh(run)
        if run.status == "completed":
            review = market_snapshot_date_for_run(run) or run.run_date
            pc = ensure_post_close_phase_c_task(
                db,
                review_date=review,
                run_id=run.id,
                run_date=run.run_date,
                reason="cli_continue",
            )
            print("phase-c ensure:", json.dumps(pc, ensure_ascii=False, default=str))
    except Exception as e:
        print(f"phase-c ensure 跳过: {e}")


def cmd_preopen(db):
    from app.services.manual_ai_preopen import create_preopen_run
    try:
        res = create_preopen_run(db, force=bool(FORCE), force_reason=FORCE or "")
    except Exception as e:
        print("preopen 失败：", e)
        sys.exit(2)
    print(json.dumps(res, ensure_ascii=False, default=str))
    print(f"下一步：python scripts/manual_ai.py dump {res['task_id']}")
    print(f"打分后：python scripts/manual_ai.py check {res['task_id']} RESULT.json")
    print(f"提交：python scripts/manual_ai.py submit {res['task_id']} RESULT.json" + (" --no-push" if NO_PUSH else ""))
    print("注意：submit 后会按上一交易日收盘做同规则推荐入库（preopen_recs，不占收盘 phase_b）；收盘流程去重待买池，不重复买入。")



def cmd_phase_c(db, date_str=None):
    """Create (or reuse) a manual phase_c task for a trading day. Idempotent."""
    from datetime import date as _date
    from app.services.manual_ai_service import ensure_post_close_phase_c_task
    from app.utils.time_utils import local_today
    if date_str:
        review = _date.fromisoformat(date_str)
    else:
        review = local_today()
    res = ensure_post_close_phase_c_task(
        db,
        review_date=review,
        run_date=local_today(),
        reason="cli_phase_c",
    )
    print(json.dumps(res, ensure_ascii=False, default=str))
    if res.get("task_id"):
        print(f"下一步：python scripts/manual_ai.py dump {res['task_id']}")
        print(
            f"提交：python scripts/manual_ai.py submit {res['task_id']} RESULT.json"
            + (" --no-push" if NO_PUSH else "")
        )


def parse_new_run_args(args):
    if not args:
        return {}
    if args == ['--from-collect-only']:
        return {'from_collect_only': True}
    if len(args) == 2 and args[0] == '--from-run' and args[1].isdigit() and int(args[1]) > 0:
        return {'from_run': int(args[1])}
    raise ValueError('new-run 参数无效：仅支持 --from-run N 或 --from-collect-only')


def main(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        return
    new_run_args = parse_new_run_args(argv[1:]) if argv[0] == 'new-run' else {}
    db = SessionLocal()
    try:
        cmd, args = argv[0], argv[1:]
        if cmd == "list":
            cmd_list(db)
        elif cmd == "dump":
            cmd_dump(db, *args)
        elif cmd == "check":
            _, rep = cmd_check(db, *args)
            if rep is not None and not rep["ok"]:
                sys.exit(2)
        elif cmd == "submit":
            cmd_submit(db, *args)
        elif cmd == "new-run":
            cmd_new_run(db, **new_run_args)
        elif cmd == "continue":
            cmd_continue(db, *args)
        elif cmd == "phase-c":
            cmd_phase_c(db, *args)
        elif cmd == "preopen":
            cmd_preopen(db)
        else:
            print(__doc__)
    finally:
        db.close()


if __name__ == "__main__":
    main(sys.argv[1:])
