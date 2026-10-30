"""Offline quality assertions and stage projections. No API/model calls."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import research_quality as quality
from app.services import research_workspace as workspace


ROOT = Path(__file__).resolve().parents[2] / '.run' / 'research_quality'


class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError('Invalid command arguments')


def load(path):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('Duplicate JSON key: ' + key)
            result[key] = value
        return result
    def invalid(value):
        raise ValueError('Nonfinite JSON number: ' + value)
    return json.loads(Path(path).read_text(encoding='utf-8-sig'),
                      object_pairs_hook=pairs, parse_constant=invalid)


def main():
    parser = SafeParser(description=__doc__)
    parser.add_argument('mode', choices=['freeze', 'project', 'assert', 'compare'])
    parser.add_argument('--bundle')
    parser.add_argument('--labels')
    parser.add_argument('--input')
    parser.add_argument('--baseline')
    parser.add_argument('--market-date')
    parser.add_argument('--scope', choices=sorted(quality.SCOPES))
    parser.add_argument('--include', action='append', default=[])
    parser.add_argument('--previous')
    parser.add_argument('--changes')
    parser.add_argument('--artifact-root', type=Path, default=ROOT)
    view = parser.add_mutually_exclusive_group()
    view.add_argument('--full', action='store_true')
    view.add_argument('--context-only', action='store_true')
    try:
        args = parser.parse_args()
        if args.context_only and args.mode != 'project':
            raise ValueError('Context-only requires project')
        if args.mode == 'freeze':
            value = load(args.input)
            if 'bundle_hash' in value:
                workspace.validate_bundle(value)
                result = value
            else:
                result = workspace.prepare(value, args.market_date)
        else:
            bundle, labels = load(args.bundle), load(args.labels)
            if args.mode == 'project':
                result = quality.project(bundle, labels, scope=args.scope, include=args.include,
                                         previous=load(args.previous) if args.previous else None,
                                         changes=load(args.changes) if args.changes else None)
            elif args.mode == 'assert':
                result = quality.assertions(bundle, labels, load(args.input))
            else:
                result = quality.compare(bundle, labels, load(args.baseline), load(args.input))
        if args.mode in {'freeze', 'project'}:
            frozen = result if args.mode == 'freeze' else bundle
            bundle_path = workspace.save_artifact(args.artifact_root, 'bundles', frozen)
            path = (bundle_path if args.mode == 'freeze' else
                    workspace.save_artifact(args.artifact_root, 'evaluations', result))
            summary = {'artifact_path': str(path), 'artifact_hash': workspace.digest(result),
                       'bundle_path': str(bundle_path), 'bundle_hash': frozen['bundle_hash'],
                       'input_hash': frozen['input_hash'], 'title_count': len(frozen['records']),
                       'omitted_count': len(result.get('omitted_fields', [])),
                       'human_reading_verified': False, 'submission_authorized': False}
            if args.context_only:
                result = {**summary, **quality.context_only(result)}
            elif not args.full:
                if args.mode == 'project':
                    summary['context_hash'] = result['context_hash']
                    summary['titles_hash'] = workspace.digest(result['context']['titles'])
                result = summary
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False))
        return 0 if result.get('passed', result.get('comparable_quality_pass', True)) else 1
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OSError, RecursionError):
        print(json.dumps({'passed': False, 'error': 'invalid_input_or_artifact',
                          'notice': 'Check arguments, JSON schema, integrity and local file access.'}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
