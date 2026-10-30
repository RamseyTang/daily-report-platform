"""Local compact handoffs; remote access is limited to exact-task GET."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import research_handoff as handoff
from app.services import research_evidence as evidence
from app.services import research_workspace as rw
from research_workspace import load, load_bundle, load_checkpoint, fetch_task
from research_io_guard import context_options, require_context, emit_bounded


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['create', 'resume', 'index', 'read', 'check'])
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--bundle')
    parser.add_argument('--progress')
    parser.add_argument('--notes')
    parser.add_argument('--output')
    parser.add_argument('--handoff')
    parser.add_argument('--previous')
    parser.add_argument('--evidence', help='Hash-named critical-original ledger checkpoint')
    parser.add_argument('--screening-only', action='store_true',
                        help='Check screening structure only; never a final decision precheck or submission approval')
    parser.add_argument('--pointer')
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--limit', type=int, default=20)
    parser.add_argument('--max-chars', type=int, default=8000)
    context_options(parser)
    a = parser.parse_args()
    if a.screening_only and (a.mode != 'check' or a.evidence):
        parser.error('--screening-only requires check without --evidence; use a separate final check')
    try:
        if a.mode == 'read':
            require_context(a)
        if not 512 <= a.max_chars <= 12000:
            raise ValueError('Output budget must be 512..12000')
        if a.mode == 'resume':
            packet = load_checkpoint(a.handoff)
            out = handoff.resume(a.root, packet, fetch_task(packet['task_id']))
        else:
            bundle = load_bundle(a.bundle)
            if a.mode == 'create':
                if not a.evidence:
                    raise ValueError('Evidence ledger required; incomplete ledgers may be handed off')
                ledger = load_checkpoint(a.evidence)
                evidence.validate(ledger, bundle)
                ledger_path = rw.save_artifact(a.root, 'checkpoints', ledger)
                notes = load(a.notes)
                notes['evidence_progress'] = {'kind': 'checkpoints', 'hash': ledger_path.stem}
                out = handoff.create(a.root, bundle, load_checkpoint(a.progress),
                                     fetch_task(bundle['task_id']), notes)
            elif a.mode == 'index':
                out = handoff.section_index(bundle, load_bundle(a.previous) if a.previous else None)
            elif a.mode == 'check':
                out = handoff.check_decision(bundle, load(a.output))
                if a.screening_only:
                    if out.get('status') == 'local_contract_ok':
                        out['status'] = 'screening_contract_ok'
                    out.update(verification_scope='screening_only', final_precheck_passed=False,
                               submission_authorized=False,
                               evidence_status={'status': 'not_checked'},
                               notice='Structure only. Sources, investment conclusions and admission remain unverified. '
                                      'Run the final check with required evidence before submission; this result cannot replace it.')
                else:
                    review = (evidence.summary(a.root, load_checkpoint(a.evidence), bundle)
                              if a.evidence else {'status': 'blocked_missing_evidence_ledger'})
                    out['evidence_status'] = review
                    if review['status'] != 'evidence_checks_recorded':
                        out['status'] = 'blocked_critical_evidence'
            else:
                out = handoff.read_section(bundle, a.pointer, offset=a.offset,
                                           limit=a.limit, max_chars=a.max_chars)
        emit_bounded(out, max_chars=a.max_chars)
        expected = 'screening_contract_ok' if a.screening_only else 'local_contract_ok'
        if a.mode == 'check' and out.get('status') != expected:
            parser.exit(2, 'Decision precheck blocked; resolve required evidence and contract issues.\n')
    except Exception as exc:
        # Do not echo arbitrary payloads, remote response bodies or credentials.
        parser.exit(1, f'Handoff failed ({type(exc).__name__}); check identity, hashes and bounded input.\n')


if __name__ == '__main__':
    main()
