"""pipeline_service 拆分后必须保持外部 import 路径不变。"""


def test_external_imports_still_work():
    """外部模块（dashboard / pipeline / positions）依赖的所有符号必须仍可从
    app.services.pipeline_service 导入，否则就是破坏性重构。"""
    from app.services.pipeline_service import (
        # cache
        AI_CACHE_DIR, STAGE_CACHE_DIR, _ai_cache_path, _stage_cache_path, StageCache,
        # parsers
        _parse_pub_time, _parse_date,
        # state
        _pipeline_state, get_pipeline_state, _parse_interrupted_meta,
        # cleanup
        cleanup_today_analysis, find_resumable_run,
        # persistence
        _save_indices, _save_snapshots, _save_analysis, _save_recommendations,
        # industry
        _get_stock_industry_with_reason, _is_suspicious_sector, _lookup_sector,
        # 主入口 + sync
        run_full_pipeline, _sync_positions_to_db,
    )
    # smoke：确认它们都是 callable / 可用对象
    assert callable(_ai_cache_path)
    assert callable(_stage_cache_path)
    assert isinstance(_pipeline_state, dict)
    assert callable(get_pipeline_state)
    assert callable(cleanup_today_analysis)
    assert callable(find_resumable_run)
    assert callable(run_full_pipeline)


def test_subpackage_modules_independently_importable():
    """子模块本身也要能直接 import，不依赖 pipeline_service 间接 re-export。"""
    from app.services.pipeline import cache, parsers, state, cleanup, persistence, industry
    assert cache.StageCache
    assert parsers._parse_pub_time
    assert isinstance(state._pipeline_state, dict)
    assert callable(cleanup.cleanup_today_analysis)
    assert callable(persistence._save_indices)
    assert callable(industry._is_suspicious_sector)


def test_state_dict_shared_between_facade_and_module():
    """关键：facade re-export 的 _pipeline_state 必须与子模块是同一对象，
    否则 run_full_pipeline 改的状态前端读不到。"""
    from app.services.pipeline_service import _pipeline_state as a
    from app.services.pipeline.state import _pipeline_state as b
    assert a is b, "facade 与子模块的 _pipeline_state 必须是同一对象"
