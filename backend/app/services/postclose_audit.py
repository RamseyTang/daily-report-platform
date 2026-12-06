"""Evidence checks for future historical-close runs; no IO or trading effects."""
from datetime import datetime


def check_nav_repeat(existing, proposed):
    """Never rewrite a previously recorded strategy NAV on repeated closure."""
    for key, value in proposed.items():
        if getattr(existing, key, None) != value:
            raise ValueError('tracker 重建净值来源冲突，保留已有记录：' + key)


def coverage_audit(state, target):
    status = state.get('status')
    if status == 'waiting_close':
        return 'waiting_close'
    if status == 'failed':
        return 'failed'
    if str(state.get('target_date'))[:10] != str(target):
        return 'stale_metadata'
    if not state.get('coverage_known') or state.get('total') is None:
        return 'coverage_unknown'
    if state.get('stale') or state.get('missing') != 0 or not state.get('covered'):
        return 'partial'
    if state.get('covered') != state.get('total'):
        return 'partial'
    if str(state.get('last_success_target_date') or '') != str(target):
        return 'stale_success_marker'
    return 'completed' if status == 'completed' else 'unconfirmed'


def assert_historical_news_window(run, cache, executed_at):
    target = getattr(run, 'market_snapshot_date', None) or run.run_date
    if not target or target >= executed_at.date() or not cache.has('raw_news'):
        return
    cutoff = datetime.combine(target, datetime.min.time()).replace(hour=15)
    raw_end = cache.get('raw_news_window_end')
    try:
        end = datetime.fromisoformat(raw_end)
        valid = end <= cutoff
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError('历史收盘新闻缓存缺少可信截止或越过目标日15:00；拒绝评分，需单独审计')
    for item in cache.get('raw_news') or []:
        try:
            published = datetime.fromisoformat(str(item.get('pub_time') or ''))
            valid = published <= cutoff
        except (TypeError, ValueError):
            valid = False
        if not valid:
            raise ValueError('历史新闻发布时间未知或超过截止；不可纳入干净评估')
