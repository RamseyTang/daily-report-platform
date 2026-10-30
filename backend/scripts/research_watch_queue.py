"""Project a frozen research queue to stdout; never write source or production DB."""

import argparse
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.research_watch_queue import evaluate_queue


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('artifact', type=Path)
    args = parser.parse_args()
    try:
        raw = args.artifact.read_bytes()
        result = evaluate_queue(json.loads(raw))
        result['input_sha256'] = hashlib.sha256(raw).hexdigest()
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.exit(2, f'Research queue rejected: {exc}\n')


if __name__ == '__main__':
    main()
