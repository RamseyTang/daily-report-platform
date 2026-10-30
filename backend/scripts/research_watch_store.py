"""Manage the independent research journal. Never imports or edits trading accounts."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.research_watch_store import (
    load_queue, list_revisions, save_revision, recover_quotes,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('status')
    commands.add_parser('history')
    commands.add_parser('recover-quotes')
    command = commands.add_parser('import')
    command.add_argument('artifact', type=Path)
    command.add_argument('--expected-revision', required=True, type=int)
    args = parser.parse_args()
    try:
        if args.command == 'status':
            result = load_queue()
        elif args.command == 'history':
            result = list_revisions()
        elif args.command == 'recover-quotes':
            result = recover_quotes()
        else:
            result = save_revision(json.loads(args.artifact.read_bytes()), args.expected_revision)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        parser.exit(2, 'Research journal operation rejected; check input and revision.\n')


if __name__ == '__main__':
    main()
