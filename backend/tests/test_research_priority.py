from copy import deepcopy
from app.services.research_priority import evidence_fingerprint, select_ready


def test_completed_unchanged_research_yields_budget_to_new_candidate():
    a = {'code': 'A', 'checks': [{'field':'profit','value':1}], 'thesis':'growth'}
    a['daily_reviews'] = [{'outcome':'valuation_wait','assessment':{'finding':'wait'},
        'recorded_at':'2026-10-28T08:00:00+08:00', 'research_evidence_fingerprint':evidence_fingerprint(a)}]
    originals = {'a':a, 'b':{'code':'B'}}
    items = [{'id':i,'state':'watch','review_due':True,'opportunity_score':s} for i,s in [('a',100),('b',50)]]
    before = deepcopy(originals)
    assert select_ready(items, originals, 1) == (['b'],['a'],[])
    a['review_due_at'] = '2026-10-29T08:00:00+08:00'
    assert select_ready(items, originals, 1)[1] == ['a']
    a['checks'][0]['value'] = 2
    assert select_ready(items, originals, 2) == (['b','a'],[],[])
    assert before['a']['checks'][0]['value'] == 1


def test_legacy_review_rotates_after_never_reviewed_and_keeps_budget_wait_visible():
    items = [{'id':i,'state':'watch','review_due':True,'opportunity_score':s} for i,s in [('a',100),('b',50),('c',40)]]
    originals = {'a':{'daily_reviews':[{'outcome':'candidate_review','assessment':{},'recorded_at':'2026-10-28T08:00:00+08:00'}]},'b':{},'c':{}}
    assert select_ready(items, originals, 1) == (['b'],[],['c','a'])
    assert select_ready(items, originals, 0) == ([],[],['b','c','a'])
    items[1]['state']='risk_review'
    assert select_ready(items, originals, 1)[0] == ['c']


def test_new_failure_cancels_old_success_reuse():
    row = {'code':'A'}
    row['daily_reviews'] = [{'outcome':'candidate_review','assessment':{},
        'research_evidence_fingerprint':evidence_fingerprint(row)},
        {'outcome':'evidence_blocked','recorded_at':'2026-10-28T08:00:00+08:00'}]
    items = [{'id':'a','state':'watch','review_due':True,'opportunity_score':100}]
    assert select_ready(items, {'a':row}, 1) == (['a'],[],[])
