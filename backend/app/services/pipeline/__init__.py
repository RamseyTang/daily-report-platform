"""pipeline 子包：拆分自原 pipeline_service.py 的纯辅助层。

模块划分：
- cache         : 阶段缓存 / AI 缓存路径 + StageCache
- parsers       : 时间字段归一化（_parse_pub_time / _parse_date）
- state         : 进程内 pipeline 运行状态
- cleanup       : cleanup_today_analysis / find_resumable_run
- persistence   : 各阶段结果落库（_save_indices/_save_snapshots/...）
- industry      : 股票行业查询 + _lookup_sector / _is_suspicious_sector

run_full_pipeline 主流程仍在 pipeline_service.py，
通过本子包提供的辅助函数完成阶段编排。
"""
