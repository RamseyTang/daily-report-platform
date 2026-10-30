"""Immutable critical-original ledger; local only, no trading writes."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import research_evidence as evidence
from app.services import research_workspace as rw
from research_workspace import load, load_checkpoint
from research_io_guard import context_options, require_context, emit_bounded


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['freeze', 'read', 'ack', 'check'])
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--state')
    parser.add_argument('--input')
    parser.add_argument('--source')
    parser.add_argument('--page', type=int)
    parser.add_argument('--offset', type=int, default=0)
    context_options(parser)
    a = parser.parse_args()
    try:
        if a.mode == 'read':
            require_context(a)
        state = load(a.input) if a.mode == 'freeze' else load_checkpoint(a.state)
        if a.mode == 'freeze':
            implicit = [s.get('id') for s in state.get('sources', [])
                        if s.get('verification_mode') not in {'full', 'decision_scope'}]
            if implicit:
                parser.exit(2, 'Select decision_scope for new research originals; explicit full is reserved for justified full-document verification. Existing checkpoints remain readable. Sources: ' + ', '.join(map(str, implicit)) + '\n')
        evidence.validate(state)
        if a.mode == 'read':
            emit_bounded(evidence.fragment(state, a.source, a.page, a.offset))
            return
        if a.mode == 'ack':
            receipt = load(a.input)
            evidence.verify_receipt(state, receipt)
            state.setdefault('receipts', []).append(receipt)
        result = evidence.check(state)
        path = rw.save_artifact(a.root, 'checkpoints', state)
        evaluation = rw.save_artifact(a.root, 'evaluations', result)
        emit_bounded({'state': str(path), 'evaluation': str(evaluation),
                      'status': result['status'], 'issue_count': len(result['issues']),
                      'unread_interval_count': len(result['remaining']),
                      'verification_scope': result['verification_scope'],
                      'required_unread_interval_count': len(result['required_remaining']),
                      'outside_scope_unread_interval_count': len(result['outside_scope_unread']),
                      'next_required_unread': result['required_remaining'][0] if result['required_remaining'] else None,
                      'next_unread': result['remaining'][0] if result['remaining'] else None,
                      'submission_authorized': False})
        if a.mode == 'check' and result['status'] != 'evidence_checks_recorded':
            parser.exit(2, 'Critical-original checks incomplete; retain unresolved evidence and continue from checkpoint.\n')
    except (ValueError, KeyError, TypeError, OSError, IndexError, StopIteration):
        parser.exit(1, 'Evidence operation failed; verify identity, original hashes, pages and receipts.\n')


if __name__ == '__main__':
    main()
