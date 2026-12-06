"""Official close-decision queue and delayed opening-fill accounting. No IO on import."""
from datetime import datetime, time, date, timedelta
from math import isfinite
from zoneinfo import ZoneInfo


def market_time(now):
    if now.tzinfo is None:
        raise ValueError('timezone-aware execution clock required')
    return now.astimezone(ZoneInfo('Asia/Shanghai'))


def executable(now, is_trading_day):
    now = market_time(now)
    t = now.time()
    # Auction price cannot be known before 09:25; earliest supported fill is 09:30.
    return is_trading_day(now.date()) and (time(9,30) <= t < time(11,30) or time(13) <= t < time(15))


def daily_decision(position, close, features, cfg, negative=False):
    from app.services.short_strategy import exit_decision, evaluate_stored_invalidate_clauses
    from app.services.condition_grammar import invalidation_clauses, close_exit_clause, render_invalidate_rules
    p = dict(position)
    for field in ('invalidate_condition','thesis_invalidation'):
        kept=[]
        for clause in invalidation_clauses(str(p.get(field) or '')):
            parsed=close_exit_clause(clause)
            if not parsed: raise ValueError('Unknown exit clause; review rejected')
            if parsed[0]!='holding_days': kept.append(clause)
        p[field]='；'.join(kept)
    rules=p.get('invalidate_rules') or []
    if not isinstance(rules,list): raise ValueError('Invalid structured rules')
    kept=[]
    for rule in rules:
        text=render_invalidate_rules([rule]); parsed=close_exit_clause(text)
        if not parsed: raise ValueError('Unknown structured exit clause')
        if parsed[0]!='holding_days': kept.append(text)
    if kept: p['invalidate_condition']='；'.join([p.get('invalidate_condition',''),*kept]).strip('；')
    c=dict(cfg)
    from app.services.short_strategy import CLOSE_MA_KINDS, evaluate_ma_kind
    for field in ('invalidate_condition', 'thesis_invalidation'):
        for clause in invalidation_clauses(p.get(field,'')):
            parsed=close_exit_clause(clause)
            if parsed and parsed[0] in CLOSE_MA_KINDS:
                _, missing=evaluate_ma_kind(parsed[0],close,features or {})
                if missing: raise ValueError('Missing exit feature: '+str(missing))
    stored=lambda:evaluate_stored_invalidate_clauses(p,close=close,days_held=position.get('days_held',0),features=features,cfg=c,
        honor_stored_news=True,negative_codes={str(p.get('code'))} if negative else set(),allow_parseable_thesis=True)
    has_exact=any(close_exit_clause(x)[0]=='close_price' for x in invalidation_clauses(p.get('invalidate_condition','')))
    mechanical=lambda:exit_decision(p['entry_price'],close,p.get('highest_price'),p.get('days_held',0),
        negative_news=negative,cfg=c,features=features,skip_max_hold=True,skip_stop_loss=has_exact)
    return (stored() or mechanical()) if has_exact else (mechanical() or stored())


class ReviewResults(list):
    def __init__(self, queued, failures):
        super().__init__(queued)
        self.failures = failures


def apply_daily_exit_review(tracker, snapshot, *, decision_date, now, is_trading_day, cfg, features=None,
                          negative_codes=(), enabled=False):
    if enabled is not True:
        if enabled is not False: raise ValueError('Unknown feature flag')
        return []
    now=market_time(now)
    if decision_date>now.date() or not is_trading_day(decision_date): raise ValueError('Invalid decision date')
    if decision_date==now.date() and now.time()<time(15): raise ValueError('Official close not available yet')
    planned=[]
    failures=[]
    for p in tracker.get_open_positions():
        if str(p['entry_date'])[:10]>=decision_date.isoformat(): continue
        try:
            q=snapshot.get(p['code']) or {}
            close=q.get('price')
            if not isinstance(close,(int,float)) or not isfinite(close) or close<=0: raise ValueError('Missing official close')
            d=daily_decision(p,close,(features or {}).get(p['code'],{}),cfg,p['code'] in negative_codes)
            if d:
                planned.append(dict(position_id=p['id'],code=p['code'],decision_date=decision_date.isoformat(),
                    decision_close=close,reason=d['reason'],category=d['category'],status='pending',
                    kind='post_close_next_official_open'))
        except (ValueError, TypeError, KeyError) as error:
            failure=dict(position_id=p['id'],code=p.get('code'),decision_date=decision_date.isoformat(),
                status='review_failed',reason=str(error),recorded_at=now.isoformat())
            tracker.record_post_close_review_failure(failure)
            failures.append(failure)
    # Valid rows proceed; failed rows have a separate durable review receipt.
    return ReviewResults(tracker.queue_post_close_exits(planned), failures)


def target_fill_day(decision_date, entry_date, verified):
    cursor = date.fromisoformat(max(str(decision_date)[:10], str(entry_date)[:10]))
    for _ in range(370):
        cursor += timedelta(days=1)
        answer = verified(cursor)
        if answer is None: raise ValueError('calendar_unverified')
        if answer is True: return cursor
    raise ValueError('calendar_target_unavailable')


def execute_orders(tracker, queue, *, now, is_trading_day, official_open,
                   coverage_complete=lambda day: False, holding_days=None, allow_supersede_insurance=False):
    now = market_time(now)
    positions = {p['id']: p for p in tracker.get_open_positions()}
    state = getattr(tracker, '_data', {})
    closed = {p['id']: p for p in state.get('closed', [])} if isinstance(state,dict) else {}
    filled = []
    for order in queue:
        if order.get('status') in ('filled', 'cancelled'): continue
        if order.get('status') == 'conflict_review':
            if not allow_supersede_insurance: continue
            order['status'] = 'pending'
        order['last_checked_at'] = now.isoformat()
        mutation_started = False
        try:
            if order.get('status') != 'pending' or order.get('kind') != 'post_close_next_official_open':
                raise ValueError('unknown_queue_state')
            p = positions.get(order['position_id']) or closed.get(order['position_id'])
            if p is None: raise ValueError('position_identity_missing')
            target = target_fill_day(order['decision_date'], p['entry_date'], is_trading_day)
            skipped = []
            while True:
                order['target_fill_day'] = target.isoformat()
                effective = datetime.combine(target, time(9,30), ZoneInfo('Asia/Shanghai'))
                if now < effective: raise ValueError('awaiting_effective_open_time')
                evidence = official_open(order['code'], target)
                if evidence and evidence.get('open') is not None and evidence.get('volume', 1) > 0:
                    break
                if not coverage_complete(target): raise ValueError('awaiting_official_open_ingest')
                # A missing price in a nonzero-volume row is corruption, not suspension.
                if evidence and evidence.get('volume', 0) > 0: raise ValueError('missing_open_evidence')
                skipped.append(target.isoformat())
                target = target_fill_day(target, target, is_trading_day)
            if evidence.get('date') != target.isoformat() or evidence.get('code') != order['code']:
                raise ValueError('evidence_identity_mismatch')
            if evidence.get('adjustment_basis') != 'unadjusted' or evidence.get('is_active') is not True or evidence.get('source_dataset_version') not in ('cn_daily_unadjusted_tushare_daily_v1','cn_daily_unadjusted_tencent_unadjusted_v1'):
                raise ValueError('unsupported_open_evidence')
            observed = market_time(datetime.fromisoformat(evidence.get('observed_at') or evidence['published_at']))
            if observed > now or observed < effective.replace(hour=9,minute=25): raise ValueError('open_evidence_time_invalid')
            price = evidence['open']
            if not isinstance(price,(int,float)) or not isfinite(price) or price <= 0: raise ValueError('invalid_open_price')
            if 'low' in evidence and not evidence['low'] <= price <= evidence['high']: raise ValueError('open_outside_daily_range')
            days = holding_days(date.fromisoformat(p['entry_date'][:10]), target) if holding_days else None
            context = dict(exit_reason_category=order['category'], effective_exit_date=target.isoformat(),
                effective_exit_time='09:30:00', effective_days_held=days,
                execution_source='post_close_next_official_open:'+order['decision_date'])
            if order['position_id'] in closed:
                order.update(status='conflict_review', last_error='position_already_closed',
                    conflict_open=dict(evidence), conflict_existing_exit=dict(p))
                if not allow_supersede_insurance: continue
                mutation_started = True
                result = tracker.supersede_insurance_exit(p['id'], price, order['reason'], **context)
            else:
                mutation_started = True
                result = tracker.close_position(p['id'],price,order['reason'],**context)
            if result:
                tracker._cancel_closed_insurance(p['id'])
                for insurance in (state.get('pending_sells_archive', []) if isinstance(state,dict) else []):
                    if insurance.get('position_id') == p['id'] and insurance.get('status') == 'cancelled' and insurance.get('archive_reason') == '原持仓已平仓，取消关联待卖':
                        insurance['archive_reason']='已按收盘离场队列以官方开盘价平仓，取消关联保险待卖'
                order.update(status='filled',fill_date=target.isoformat(),fill_time='09:30:00+08:00',fill_price=price,
                    price_source='StockKline.open',source_dataset_version=evidence['source_dataset_version'],
                    ingested_at=observed.isoformat(),executed_at=now.isoformat(),skipped_days=skipped,last_error=None,
                    audit_note=f"{order['decision_date']} 收盘决策，{target} 09:30 官方开盘价成交；于 {observed.isoformat()} 入库，于 {now.isoformat()} 补记")
                if result.get('superseded_exit'):
                    order['audit_note'] += '；以更早官方开盘成交替代保险成交，原事实保存在 superseded_exit'
                filled.append(dict(order))
        except Exception as error:
            # Read/validation failures are isolated. A mutation failure must abort
            # the enclosing locked write, never persist potentially partial state.
            if mutation_started:
                raise
            order['last_error']=str(error)
            order['awaiting_reason']=str(error)
    return filled


def apply_official_close_review(tracker, snapshot, analyzed_news, *, cfg, features, extra_negative_codes, decision_date):
    from app.services.short_strategy import negative_codes_from_news
    from app.utils.trading_dates import verified_trading_day
    negative = negative_codes_from_news(analyzed_news or [], tracker.get_open_positions(), cfg['negative_news_min_score']) | set(extra_negative_codes or [])
    return apply_daily_exit_review(tracker, snapshot, decision_date=decision_date,
        now=datetime.now(ZoneInfo('Asia/Shanghai')), is_trading_day=lambda d: verified_trading_day(d)[0] is True,
        cfg=cfg, features=features, negative_codes=negative, enabled=True)


def stored_official_open(db, code, day, now):
    """Read existing verified daily opening values only; never fetch or guess.

    updated_at is ingestion evidence, NOT the exchange publication timestamp.
    Missing current-day ingestion evidence leaves the order pending.
    """
    from app.models.kline import StockKline
    rows = db.query(StockKline).filter(StockKline.code == code, StockKline.date == day,
        StockKline.is_active.is_(True), StockKline.adjustment_basis == 'unadjusted').all()
    supported = {'cn_daily_unadjusted_tushare_daily_v1', 'cn_daily_unadjusted_tencent_unadjusted_v1'}
    if rows and not any(r.source_dataset_version in supported for r in rows):
        raise ValueError('unsupported_open_evidence')
    rows = [r for r in rows if r.source_dataset_version in supported]
    if not rows: return None
    if len({r.open for r in rows}) != 1: raise ValueError('evidence_conflict')
    row = rows[0]
    observed = row.updated_at
    if not observed: return None
    if observed.tzinfo is None: observed = observed.replace(tzinfo=ZoneInfo('Asia/Shanghai'))
    observed = market_time(observed)
    if observed > market_time(now) or observed < datetime.combine(day,time(9,25),ZoneInfo('Asia/Shanghai')):
        raise ValueError('open_evidence_time_invalid')
    return dict(code=code, date=day.isoformat(), open=row.open, is_active=True,
        adjustment_basis='unadjusted', source_dataset_version=row.source_dataset_version,
        low=row.low, high=row.high, volume=row.volume,
        observed_at=observed.isoformat(), evidence_time_kind='database_ingestion')


def execute_official_open_queue(db, tracker):
    from app.services.daily_kline_sync import get_daily_kline_sync_status_for_date
    def complete(day):
        state = get_daily_kline_sync_status_for_date(db,day)
        return state.get('coverage_audit_status') == 'completed' and str(state.get('last_success_target_date') or '') >= day.isoformat()
    return tracker.execute_post_close_exits(enabled=True, coverage_complete=complete,
        official_open=lambda code, day: stored_official_open(db, code, day, datetime.now(ZoneInfo('Asia/Shanghai'))))


def catch_up_official_open_exits(db, *, sync_positions=False):
    from app.utils.legacy_bridge import init_legacy_path
    init_legacy_path()
    from tracker.position_tracker import PositionTracker
    filled = []
    try:
        tracker = PositionTracker()
        filled = execute_official_open_queue(db, tracker)
        if sync_positions:
            from app.services.pipeline_service import _sync_positions_to_db
            _sync_positions_to_db(db, tracker)
            db.flush()
        pending = tracker.get_post_close_exit_queue()
        conflicts = [q for q in tracker._data.get('post_close_exit_queue', []) if q.get('status') == 'conflict_review']
        return dict(status='partial' if pending or conflicts else 'completed',filled=len(filled),pending=len(pending),conflicts=len(conflicts),
                    errors=[q.get('last_error') for q in pending if q.get('last_error')], pending_orders=pending)
    except Exception as error:
        return dict(status='failed',filled=len(filled),pending=None,errors=[str(error)])
