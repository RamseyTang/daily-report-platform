"""Offline series inventory. Reuses strict pair gates; never calls a model."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services import research_quality as quality
from research_quality import load


def summarize(entries, loader=load):
    results, seen = [], set()
    totals = {side: {key: 0 for key in ('input', 'cached_input', 'output', 'total', 'uncached_input', 'model_calls')}
              for side in ('baseline', 'trial')}
    for index, entry in enumerate(entries):
        row = {'index': index, 'status': 'pending'}
        results.append(row)
        required = ('bundle', 'labels', 'baseline', 'trial')
        row['missing'] = [key for key in required if not entry.get(key)]
        if row['missing']:
            continue
        try:
            bundle, labels, baseline, trial = [loader(entry[key]) for key in required]
            identity = bundle['input_hash']
            if identity in seen:
                row['status'] = 'duplicate_input'
                continue
            seen.add(identity)
            result = quality.compare(bundle, labels, baseline, trial)
            row.update(status='passed' if result['comparable_quality_pass'] else 'failed', result=result,
                       market_date=bundle['market_date'], input_hash=identity)
            if row['status'] == 'passed':
                for side in totals:
                    for key in totals[side]:
                        totals[side][key] += result['usage'][side][key]
        except (ValueError, TypeError, KeyError, OSError, AttributeError):
            row['status'] = 'invalid_artifact'
    passed = sum(row['status'] == 'passed' for row in results)
    dates = {row['market_date'] for row in results if row['status'] == 'passed'}
    return {'schema_version': 'research-pair-series-v1', 'pairs': results,
            'passed_unique_inputs': passed, 'passed_market_dates': len(dates),
            'usage_of_passed_pairs': totals if passed else None,
            'token_delta_trial_minus_baseline': totals['trial']['total'] - totals['baseline']['total'] if passed else None,
            'independent_forward_runs_verified': False, 'production_promotion': False,
            'notice': 'Counts do not prove independent forward runs, actual reading or billing savings. Usage is supplied evidence, not independently metered here.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    manifest = load(args.manifest)
    if not isinstance(manifest, dict) or not isinstance(manifest.get('pairs'), list):
        raise ValueError('Manifest requires pairs array')
    root = args.manifest.resolve().parent
    result = summarize(manifest['pairs'], loader=lambda name: load(root / name))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf-8') as target:
        json.dump(result, target, ensure_ascii=False, indent=2, allow_nan=False)
    print(json.dumps({'output': str(args.output), 'passed_unique_inputs': result['passed_unique_inputs'],
                      'statuses': [row['status'] for row in result['pairs']], 'production_promotion': False}))


if __name__ == '__main__':
    main()
