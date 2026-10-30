"""Small early checks over the assessment facts; no report or admission side effects."""
from math import isfinite

MONEY = {'CNY': 1, '元': 1, '万元': 10000, '亿元': 100000000, 'CNY million': 1000000, 'CNY billion': 1000000000}


def preflight(assessment, framework=None):
    errors = []
    if not isinstance(assessment, dict):
        return ['assessment_missing']
    strategy = assessment.get('strategy', 'value')
    if strategy not in {'value', 'event', 'trend'}:
        errors.append('strategy_invalid')
    cash = assessment.get('cash') or {}
    actual = cash.get('framework')
    if actual not in {'industrial', 'bank', 'insurance', 'securities'} or framework and actual != framework:
        errors.append('model_business_framework_mismatch')
    valuation = assessment.get('valuation') or {}
    family = valuation.get('model_family')
    families = {'earnings_multiple', 'book_multiple', 'free_cash_flow', 'dividend', 'embedded_value', 'event_anchor', 'trend_anchor'}
    if family not in families:
        errors.append('valuation_model_family_missing_or_unknown')
    elif (family == 'free_cash_flow' and actual != 'industrial'
          or family == 'embedded_value' and actual != 'insurance'
          or family == 'event_anchor' and strategy != 'event'
          or family == 'trend_anchor' and strategy != 'trend'):
        errors.append('valuation_model_not_applicable')
    facts = assessment.get('facts') or []
    indexed = {}
    for fact in facts:
        if not isinstance(fact, dict):
            continue
        field = fact.get('field')
        if field in indexed and indexed[field] != fact:
            errors.append('ambiguous_fact:' + str(field))
        indexed[field] = fact
    if actual == 'industrial':
        fields = ['operating_cash_flow', 'net_profit', 'opening_cash', 'closing_cash',
                  'investing_cash_flow', 'financing_cash_flow', 'fx_cash_change', 'net_cash_change']
        values, periods = {}, set()
        for field in fields:
            fact = indexed.get(field) or {}
            value = fact.get('value')
            if (type(value) not in (int, float) or not isfinite(value)
                    or fact.get('unit') not in MONEY or not fact.get('period')
                    or not fact.get('source_ref') or not fact.get('locator')):
                errors.append('cash_bridge_fact_missing_or_invalid:' + field)
                continue
            values[field] = value * MONEY[fact['unit']]
            periods.add(fact['period'])
        if len(periods) > 1:
            errors.append('cash_bridge_period_mismatch')
        if len(values) == len(fields):
            tolerance = max(1, abs(values['closing_cash']) * 0.0001)
            if abs(values['closing_cash'] - values['opening_cash'] - values['net_cash_change']) > tolerance:
                errors.append('cash_balance_bridge_mismatch')
            if abs(sum(values[f] for f in ['operating_cash_flow', 'investing_cash_flow', 'financing_cash_flow', 'fx_cash_change']) - values['net_cash_change']) > tolerance:
                errors.append('cash_flow_bridge_mismatch')
    return sorted(set(errors))
