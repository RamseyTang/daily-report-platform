"""Local critical-original completeness checks; never certify semantic truth."""

import hashlib
from pathlib import Path

from app.services import research_workspace as rw


def scope_hash(source):
    """Bind an independent scope attestation to this exact source/claim revision."""
    interpretation = {k: v for k, v in source.get('interpretation', {}).items()
                      if k != 'independent_review'}
    return rw.digest({'sha256': source['sha256'],
                      'pages': [rw.digest(p['text']) for p in source['pages']],
                      'decision_scope': source.get('decision_scope'),
                      **({'visual_policy': source['visual_policy'],
                          'layout_assessments': [{'assessment': p.get('layout_assessment'), 'visual_required': p['visual_required']} for p in source['pages']]}
                         if 'visual_policy' in source else {}),
                      'interpretation': interpretation,
                      'source_url': source.get('source_url'),
                      'retrieved_at': source.get('retrieved_at'),
                      'original_complete': source.get('original_complete')})


def _scope_pages(source, issues):
    """Full mode is the legacy default; narrower coverage requires explicit review."""
    sid = source['id']
    mode = source.get('verification_mode', 'full')
    all_pages = set(range(1, source['page_count'] + 1))
    if mode == 'full':
        return all_pages
    if mode != 'decision_scope':
        raise ValueError('Unknown original verification mode')
    scope = source.get('decision_scope', {})
    selected = set()

    def require_text(value, name):
        if not isinstance(value, str) or not value.strip():
            issues.append(f'{sid}:decision_scope:{name}_missing')

    def pages(values, name, allow_empty=False):
        if (not isinstance(values, list) or (not values and not allow_empty)
                or any(type(n) is not int or n not in all_pages for n in values)
                or len(set(values)) != len(values)):
            issues.append(f'{sid}:decision_scope:{name}_invalid_pages')
            return set()
        selected.update(values)
        return set(values)

    if source.get('original_complete') is not True:
        issues.append(f'{sid}:complete_official_original_not_attested')
    for key in ('source_url', 'retrieved_at'):
        require_text(source.get(key), key)
    for key in ('decision_ref', 'relevance', 'complete_sections_tables_footnotes',
                'cross_references', 'limitations'):
        require_text(scope.get(key), key)
    claims = scope.get('claims', [])
    if not isinstance(claims, list) or not claims:
        issues.append(f'{sid}:decision_scope:claims_missing')
        claims = []
    for claim in claims:
        require_text(claim.get('conclusion'), 'claim_conclusion')
        claim_pages = pages(claim.get('pages'), 'claim')
        citations = claim.get('citations', [])
        if not isinstance(citations, list) or not citations:
            issues.append(f'{sid}:decision_scope:claim_citations_missing')
            continue
        for cite in citations:
            n, quote = cite.get('page'), cite.get('quote')
            if (type(n) is not int or n not in claim_pages or not isinstance(quote, str)
                    or not quote.strip() or quote not in source['pages'][n - 1]['text']):
                issues.append(f'{sid}:decision_scope:claim_citation_invalid')
    counter = scope.get('counter_evidence', {})
    pages(counter.get('pages'), 'counter_evidence', allow_empty=True)
    require_text(counter.get('findings'), 'counter_evidence_findings')
    independent = source.get('interpretation', {}).get('independent_review', {})
    if (independent.get('scope_adequate') is not True
            or independent.get('scope_hash') != scope_hash(source)):
        issues.append(f'{sid}:decision_scope:independent_scope_review_missing_or_stale')
    return selected


def validate(state, bundle=None):
    if state.get('version') != 1 or not isinstance(state.get('sources'), list):
        raise ValueError('Invalid evidence ledger')
    digest = state.get('input_hash', '')
    if (type(state.get('task_id')) is not int or state['task_id'] <= 0
            or not isinstance(digest, str) or len(digest) != 64
            or any(c not in '0123456789abcdef' for c in digest)):
        raise ValueError('Frozen task identity required')
    if bundle and any(state.get(k) != bundle.get(k) for k in ('task_id', 'input_hash')):
        raise ValueError('Evidence belongs to another task/input')
    ids = set()
    for source in state['sources']:
        if not source['id'] or source['id'] in ids:
            raise ValueError('Duplicate/missing original identity')
        ids.add(source['id'])
        if hashlib.sha256(Path(source['path']).read_bytes()).hexdigest() != source['sha256']:
            raise ValueError('Original changed or missing')
        pages = source['pages']
        if (type(source['page_count']) is not int or source['page_count'] < 1
                or [p['number'] for p in pages] != list(range(1, source['page_count'] + 1))):
            raise ValueError('Missing/duplicate/out-of-order pages')
        for page in pages:
            if not isinstance(page['text'], str) or type(page['visual_required']) is not bool:
                raise ValueError('Invalid page text/visual declaration')
    return state


def fragment(state, source_id, page_number, offset, limit=3000):
    validate(state)
    source = next(s for s in state['sources'] if s['id'] == source_id)
    page = source['pages'][page_number - 1] if page_number > 0 else None
    if page is None or not 1 <= limit <= 3000 or not 0 <= offset < len(page['text']):
        raise ValueError('Invalid fragment bounds')
    end = min(offset + limit, len(page['text']))
    text = page['text'][offset:end]
    return {'source': source_id, 'page': page_number, 'text': text,
            'next_offset': end if end < len(page['text']) else None,
            'receipt_template': {'source': source_id, 'original_sha256': source['sha256'],
                'page': page_number, 'page_hash': rw.digest(page['text']),
                'start': offset, 'end': end, 'fragment_hash': rw.digest(text)},
            'reading_recorded': False}


def verify_receipt(state, receipt):
    source = next(s for s in state['sources'] if s['id'] == receipt['source'])
    number = receipt['page']
    if type(number) is not int or not 1 <= number <= len(source['pages']):
        raise ValueError('Invalid receipt page')
    page = source['pages'][number - 1]
    start, end = receipt['start'], receipt['end']
    if (type(start) is not int or type(end) is not int or not 0 <= start < end <= len(page['text'])
            or end - start > 3000 or not str(receipt.get('analyst', '')).strip()
            or receipt.get('confirmed_read') is not True
            or receipt['original_sha256'] != source['sha256']
            or receipt['page_hash'] != rw.digest(page['text'])
            or receipt['fragment_hash'] != rw.digest(page['text'][start:end])):
        raise ValueError('Invalid or stale reading receipt')


def check(state, bundle=None):
    validate(state, bundle)
    issues, remaining, required_remaining, outside_scope_unread = [], [], [], []
    inventory = state.get('inventory_review', {})
    if not (inventory.get('complete') is True and inventory.get('reviewer') and inventory.get('scope')):
        issues.append('critical_source_inventory_not_reviewed')
    if not state['sources']:
        issues.append('no_critical_originals_registered')
    receipts = state.get('receipts', [])
    for receipt in receipts:
        verify_receipt(state, receipt)
    for source in state['sources']:
        sid = source['id']
        required_pages = _scope_pages(source, issues)
        if source.get('parse_complete') is not True:
            issues.append(f'{sid}:parse_incomplete')
        if not source.get('page_inventory_reviewer'):
            issues.append(f'{sid}:page_inventory_not_verified')
        for page in source['pages']:
            number, text = page['number'], page['text']
            page_remaining = []
            intervals = sorted((r['start'], r['end']) for r in receipts
                               if r['source'] == sid and r['page'] == number)
            cursor = 0
            for start, end in intervals:
                if start > cursor:
                    page_remaining.append({'source': sid, 'page': number, 'start': cursor, 'end': start})
                cursor = max(cursor, end)
            if cursor < len(text):
                page_remaining.append({'source': sid, 'page': number, 'start': cursor, 'end': len(text)})
            remaining.extend(page_remaining)
            (required_remaining if number in required_pages else outside_scope_unread).extend(page_remaining)
            visual = page.get('visual_review', {})
            needs_visual = page['visual_required'] or not text.strip()
            if Path(source['path']).suffix.lower() == '.pdf':
                if source.get('visual_policy') == 'layout_risk_v1':
                    layout = page.get('layout_assessment') or {}
                    risks = layout.get('risks')
                    if (not layout.get('reviewer') or not layout.get('basis')
                            or layout.get('page_hash') != rw.digest(text)
                            or not isinstance(risks, list)
                            or any(r not in {'table', 'ocr', 'symbols_units', 'columns', 'image', 'extraction_uncertain'} for r in risks)):
                        if number in required_pages:
                            issues.append(f'{sid}:page{number}:layout_assessment_missing_or_stale')
                        needs_visual = True
                    else:
                        needs_visual = needs_visual or bool(risks)
                else:
                    needs_visual = True  # Existing ledgers keep their original obligations.
            if number in required_pages and needs_visual and not (
                    visual.get('reviewer') and visual.get('findings')
                    and visual.get('status') == 'verified'):
                issues.append(f'{sid}:page{number}:visual_review_missing')
        review = source.get('interpretation', {})
        for key in ('analyst', 'conclusion', 'quantities_units_periods', 'limitations', 'counter_evidence'):
            if not isinstance(review.get(key), str) or not review[key].strip():
                issues.append(f'{sid}:interpretation:{key}_missing')
        citations = review.get('citations', [])
        if not citations:
            issues.append(f'{sid}:citations_missing')
        for cite in citations:
            n = cite.get('page')
            if (type(n) is not int or not 1 <= n <= len(source['pages'])
                    or not cite.get('quote') or cite['quote'] not in source['pages'][n - 1]['text']):
                issues.append(f'{sid}:citation_not_in_original_text')
            elif n not in required_pages:
                issues.append(f'{sid}:citation_outside_decision_scope')
        independent = review.get('independent_review', {})
        if (not independent.get('reviewer') or independent['reviewer'] == review.get('analyst')
                or independent.get('verdict') != 'accepted' or not independent.get('notes')):
            issues.append(f'{sid}:independent_interpretation_review_missing_or_unresolved')
        if source.get('unresolved'):
            issues.append(f'{sid}:unresolved_source_conflicts')
    if required_remaining:
        issues.append('unread_original_fragments')
    return {'status': 'blocked' if issues else 'evidence_checks_recorded',
            'issues': issues, 'remaining': remaining, 'source_count': len(state['sources']),
            'required_remaining': required_remaining, 'outside_scope_unread': outside_scope_unread,
            'verification_scope': 'decision_scope' if any(s.get('verification_mode') == 'decision_scope'
                                                        for s in state['sources']) else 'full',
            'human_understanding_verified': False, 'submission_authorized': False,
            'notice': 'Receipts and reviews are attestations, not proof of comprehension or source authority.'}


def summary(root, state, bundle):
    result = check(state, bundle)
    path = rw.save_artifact(root, 'evaluations', result)
    return {'status': result['status'], 'issue_count': len(result['issues']),
            'unread_interval_count': len(result['remaining']),
            'verification_scope': result['verification_scope'],
            'required_unread_interval_count': len(result['required_remaining']),
            'outside_scope_unread_interval_count': len(result['outside_scope_unread']),
            'next_required_unread': result['required_remaining'][0] if result['required_remaining'] else None,
            'next_unread': result['remaining'][0] if result['remaining'] else None,
            'evaluation': str(path), 'human_understanding_verified': False}
