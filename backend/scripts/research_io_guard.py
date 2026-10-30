"""Bound research CLI output and reject unsafe evidence expansion, not evidence writes."""

import hashlib
import json
import os
from pathlib import Path

from research_context_usage import analyze_rollout

MAX_OUTPUT_CHARS = 12000
OUTPUT_ROOT = Path(__file__).resolve().parents[2] / '.run/research_workspace/tool_outputs'


def context_options(parser):
    parser.add_argument('--continue-in-place', action='store_true',
                        help='User-authorized main-thread continuation; retains identity, freshness and output bounds')
    parser.add_argument('--rollout', type=Path, help='Current context rollout JSONL')
    parser.add_argument('--context-thread', help='Current context ID; must match session metadata')


def require_context(args):
    """Fail closed on missing, stale, wrong-context or over-budget telemetry."""
    thread = os.environ.get('CODEX_THREAD_ID') or args.context_thread
    if not thread or not args.rollout:
        raise ValueError('context_identity_or_rollout_missing')
    if args.context_thread and args.context_thread != thread:
        raise ValueError('context_identity_mismatch')
    with args.rollout.open('rb') as stream:
        first = stream.readline(65537)
    if len(first) > 65536:
        raise ValueError('invalid_rollout_header')
    header = json.loads(first)
    if header.get('type') != 'session_meta' or header.get('payload', {}).get('id') != thread:
        raise ValueError('rollout_context_mismatch')
    usage = analyze_rollout(args.rollout)
    advisory = usage['advisory']
    if advisory['freshness'] != 'fresh' or advisory['action'] == 'unknown':
        raise ValueError('context_telemetry_unknown_or_stale')
    if advisory['action'] == 'checkpoint_then_handoff' and not getattr(args, 'continue_in_place', False):
        raise ValueError('context_handoff_required')
    if advisory['action'] in {'warn', 'checkpoint_then_handoff'}:
        # stderr remains bounded; no transcript or original evidence is echoed.
        import sys
        print('Context warning: save a compact checkpoint; keep subsequent reads bounded. No automatic agent handoff.', file=sys.stderr)


def emit_bounded(value, *, max_chars=MAX_OUTPUT_CHARS, root=OUTPUT_ROOT):
    """Preserve oversized results locally. Never return clipped evidence as read."""
    budget = min(max_chars, MAX_OUTPUT_CHARS)
    if budget < 512:
        raise ValueError('invalid_output_budget')
    encoded = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    if len(encoded) + 1 <= budget:
        print(encoded)
        return
    raw = encoded.encode('utf-8')
    digest = hashlib.sha256(raw).hexdigest()
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    path = root / (digest + '.json')
    # Identical content is immutable; exclusive create avoids partial overwrites.
    try:
        with path.open('xb') as stream:
            stream.write(raw)
    except FileExistsError:
        if path.read_bytes() != raw:
            raise ValueError('output_artifact_integrity_failure')
    response = {'status': 'output_saved_not_displayed', 'data_emitted': False,
                'reading_recorded': False, 'sha256': digest, 'chars': len(encoded),
                'artifact': str(path),
                'next_action': 'Read required child pointers with bounded paging; do not dump artifact.'}
    text = json.dumps(response, ensure_ascii=False, separators=(',', ':'))
    if len(text) + 1 > budget:
        text = json.dumps({'status': 'output_saved_not_displayed', 'data_emitted': False,
                           'sha256': digest, 'next_action': 'Use bounded artifact reader.'})
    print(text)


def read_artifact(path, pointer='', offset=0, limit=20):
    """Read an immutable output via JSON Pointer, with explicit continuation."""
    path = Path(path)
    raw = path.read_bytes()
    if path.stem != hashlib.sha256(raw).hexdigest():
        raise ValueError('artifact_hash_mismatch')
    value = json.loads(raw)
    if pointer:
        if not pointer.startswith('/'):
            raise ValueError('invalid_pointer')
        for part in pointer[1:].split('/'):
            part = part.replace('~1', '/').replace('~0', '~')
            value = value[int(part)] if isinstance(value, list) else value[part]
    if offset < 0 or not 1 <= limit <= 4000:
        raise ValueError('invalid_page')
    if isinstance(value, dict):
        rows = list(value)
        data = [{'key': k, 'pointer': pointer + '/' + k.replace('~', '~0').replace('/', '~1')}
                for k in rows[offset:offset + min(limit, 100)]]
        total = len(rows)
        kind = 'object_index_not_content'
    elif isinstance(value, list):
        total = len(value)
        data = [{'index': i, 'pointer': pointer + '/' + str(i)}
                for i in range(offset, min(total, offset + min(limit, 100)))]
        kind = 'array_index_not_content'
    elif isinstance(value, str):
        total = len(value)
        data = value[offset:offset + limit]
        kind = 'string_fragment_not_full_evidence'
    else:
        total = 1
        data = [value] if offset == 0 else []
        kind = 'scalar'
    if offset > total:
        raise ValueError('offset_out_of_range')
    end = offset + len(data)
    return {'pointer': pointer, 'kind': kind, 'data': data, 'offset': offset,
            'total': total, 'next_offset': end if end < total else None,
            'reading_recorded': False}


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Bounded immutable tool-output reader')
    parser.add_argument('--artifact', type=Path, required=True)
    parser.add_argument('--pointer', default='')
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--limit', type=int, default=4000)
    context_options(parser)
    args = parser.parse_args()
    try:
        require_context(args)
        emit_bounded(read_artifact(args.artifact, args.pointer, args.offset, args.limit))
    except (ValueError, OSError, KeyError, TypeError, IndexError, AttributeError):
        parser.exit(2, 'Read blocked; verify context telemetry, artifact hash and pointer. No evidence consumed.\n')
