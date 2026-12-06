"""S5-only expiry experiment. Never imported by live exit rules."""
from copy import deepcopy
import math


def without_time_clauses(item):
    from app.services.condition_grammar import invalidation_clauses, close_exit_clause
    copy = deepcopy(item)
    for field in ('invalidate_condition', 'thesis_invalidation'):
        clauses = invalidation_clauses(copy.get(field) or '')
        kept = []
        for clause in clauses:
            parsed = close_exit_clause(clause)
            if not parsed:
                raise ValueError('S5 未识别失效条款：' + clause)
            if parsed[0] != 'holding_days':
                kept.append(clause)
        copy[field] = '；'.join(kept)
    from app.services.condition_grammar import render_invalidate_rules
    rules = copy.get('invalidate_rules') or []
    if not isinstance(rules, list):
        raise ValueError('S5 invalid structured rules')
    kept_rules = []
    for rule in rules:
        if not isinstance(rule, dict):
            raise ValueError('S5 invalid structured rule')
        rendered = render_invalidate_rules([rule])
        if not rendered or not close_exit_clause(rendered):
            raise ValueError('S5 unknown structured rule')
        if close_exit_clause(rendered)[0] != 'holding_days':
            kept_rules.append(rule)
    copy['invalidate_rules'] = kept_rules
    if not copy.get('invalidate_condition') and kept_rules:
        copy['invalidate_condition'] = render_invalidate_rules(kept_rules)
    return copy


def expiry_review_decision(item, *, close, days_held, features, cfg, negative_news=False,
                           max_hold_days_hard=15, negative_lookup=None):
    from app.services.short_strategy import exit_decision, evaluate_stored_invalidate_clauses
    c = {**cfg, 'trail_enabled': False}
    for value in (item.get('entry_price'), close, days_held, c['max_hold_days'], max_hold_days_hard):
        if not math.isfinite(float(value)) or float(value) < 0:
            raise ValueError('S5 invalid numeric input')
    if float(close) <= 0 or float(item['entry_price']) <= 0:
        raise ValueError('S5 invalid price')
    cleaned = without_time_clauses(item)
    # Preserve protective priorities, using the existing mechanical evaluator.
    protective = exit_decision(item['entry_price'], close, item.get('peak', close), days_held,
        negative_news=negative_news, cfg={**c, 'exit_on_ma20_break': False}, skip_max_hold=True)
    if protective:
        return protective
    stored = evaluate_stored_invalidate_clauses(cleaned, close=close, days_held=days_held,
        features=features, cfg=c, include_structured_rules=True, honor_stored_news=True,
        negative_lookup=negative_lookup, audit_source='S5_expiry_review')
    if stored:
        return stored
    planned = item.get('planned_max_trading_days')
    if planned is not None and (not math.isfinite(float(planned)) or int(planned) != float(planned) or int(planned) <= 0):
        raise ValueError('S5 invalid planned maximum')
    cap = int(planned) if planned is not None and int(planned) > int(c['max_hold_days']) else int(max_hold_days_hard)
    if cap <= int(c['max_hold_days']):
        raise ValueError('S5 outer cap must exceed evaluation start')
    if days_held >= cap:
        return {'category': 'max_hold_hard', 'reason': f'持有 {days_held} 个交易日，达到外层硬上限 {cap}'}
    if days_held >= int(c['max_hold_days']):
        if any(not math.isfinite(float(features.get(k) or 0)) or float(features.get(k) or 0) <= 0
               for k in ('ma20', 'ma20_prev5')):
            raise ValueError('S5 到期评估缺少可信 MA20/prev5')
        c['exit_on_ma20_break'] = True
    trend = exit_decision(item['entry_price'], close, item.get('peak', close), days_held,
                          cfg=c, features=features, skip_max_hold=True)
    if trend and days_held >= int(c['max_hold_days']) and trend['category'] == 'trend_break':
        return {**trend, 'category': 'expiry_review_trend_break', 'reason': '到期评估：' + trend['reason']}
    return trend
