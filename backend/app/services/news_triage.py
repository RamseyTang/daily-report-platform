"""Conservative whole-payload schedule routing, never an investment score."""
import re
from app.services.scoring_terminal import digest

STATUS = 'routed_non_action'
# Full-match both fields. Extra agenda, guidance, amendments or risk text fails closed.
TITLE = re.compile(r'(?P<issuer>[\u4e00-\u9fffA-Za-z0-9*]{2,24})：关于(?:召开|举办)2026年(?:三季度|第三季度)业绩说明会的公告')
BODY = re.compile(r'证券日报网讯10月\d{1,2}日，(?P<issuer>[\u4e00-\u9fffA-Za-z0-9*]{2,24})发布公告称，公司计划于2026年11月\d{1,2}日\d{1,2}:\d{2}-\d{1,2}:\d{2}举行2026年(?:三季度|第三季度)业绩说明会。')


def build_triage(sources, *, protected_names=None):
    # None means account identity is unavailable: no automatic routing.
    protected = set(protected_names or [])
    routed = []
    for index, source in enumerate(sources):
        title = TITLE.fullmatch(str(source.get('title') or ''))
        body = BODY.fullmatch(re.sub(r'\s+', '', str(source.get('content') or '')))
        if (protected_names is None or not title or not body or title['issuer'] != body['issuer']
                or source.get('source') != '新浪财经' or source.get('trust_level') != 'secondary'
                or source.get('source_type') != 'market_news'
                or not str(source.get('url') or '').startswith('https://finance.sina.com.cn/stock/relnews/cn/')
                or any(name and name in title['issuer'] for name in protected)):
            continue
        issuer = title['issuer']
        # Any other issuer news is unknown/material until scored; keep the schedule in context too.
        if any(i != index and issuer in (str(r.get('title') or '') + str(r.get('content') or '')) for i, r in enumerate(sources)):
            continue
        routed.append({'index': index, 'source_hash': digest(source), 'frozen_source': source,
                       'scoring_status': STATUS, 'score': None,
                       'reason': 'Exact whole-text schedule-only template; no investment assessment',
                       'rule': 'schedule_only_v1', 'reopen_condition': 'Any changed content, issuer news or protected exposure'})
    return {'version': 1, 'account_scope_available': protected_names is not None, 'routed': routed,
            'model_indices': [i for i in range(len(sources)) if i not in {r['index'] for r in routed}]}


def apply_triage(items, sources, plan):
    if not plan:
        return items
    routed = plan.get('routed') or []
    indices = {r['index'] for r in routed}
    if any(r.get('index') in indices or any(i in indices for i in r.get('indices', [])) for r in items if isinstance(r, dict)):
        raise ValueError('Routed terminals are server-owned; do not submit model scores for routed indices')
    for row in routed:
        index = row['index']
        if not 0 <= index < len(sources) or digest(sources[index]) != row['source_hash']:
            raise ValueError('routed frozen source changed')
    return items + [{k:v for k,v in r.items() if k != 'frozen_source'} for r in routed]
