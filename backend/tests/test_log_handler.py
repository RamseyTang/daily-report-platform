import logging


def _record(level: int, message: str) -> logging.LogRecord:
    return logging.LogRecord("test", level, __file__, 1, message, (), None)


def test_database_log_filter_keeps_warnings_and_pipeline_milestones(app_module):
    from app.utils.log_handler import _should_persist_record

    assert _should_persist_record(_record(logging.WARNING, "上游超时"))
    assert _should_persist_record(_record(logging.ERROR, "流程失败"))
    assert _should_persist_record(_record(logging.INFO, "[A2/8] 新闻采集完成"))
    assert _should_persist_record(_record(logging.INFO, "[manual-ai] 等待 task#1"))
    assert not _should_persist_record(_record(logging.INFO, "采集到第 123 条新闻"))
    assert not _should_persist_record(_record(logging.DEBUG, "HTTP body"))
