"""Read isolated historical research metadata or guarded evidence pages. Never write business data."""
import argparse
import os
import sys
from pathlib import Path
BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))
from research_io_guard import context_options, require_context, emit_bounded


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["metadata", "read"])
    parser.add_argument("--projection", required=True)
    parser.add_argument("--stage", choices=["phase_b", "phase_c"], default="phase_b")
    parser.add_argument("--section", default="receipt")
    parser.add_argument("--expected-hash")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=20)
    context_options(parser)
    args = parser.parse_args()
    caller_cwd = Path.cwd()
    try:
        # Rollout paths belong to the caller, whereas the application's relative
        # SQLite URL/.env belongs to backend. Preserve those distinct meanings.
        if args.rollout is not None:
            args.rollout = args.rollout.expanduser().resolve()
        if args.mode == "read":
            require_context(args)
            if not args.expected_hash:
                raise ValueError("Explicit immutable input hash required")
        os.chdir(BACKEND_DIR)
        from app.database import SessionLocal, engine
        from app.services import historical_research_projection as service
        from sqlalchemy import text
        if (engine.dialect.name == "sqlite" and engine.url.database not in (None, "", ":memory:")
                and not Path(engine.url.database).is_file()):
            raise ValueError("Configured research database does not exist; readonly CLI cannot create it")
        with SessionLocal() as db:
            if db.get_bind().dialect.name == "sqlite":
                db.execute(text("PRAGMA query_only=ON"))
            value = (service.input_metadata(db, args.projection, args.stage) if args.mode == "metadata"
                     else service.read_input(db, args.projection, args.stage, section=args.section,
                         expected_hash=args.expected_hash, offset=args.offset, limit=args.limit))
            emit_bounded(value)
    except (ValueError, KeyError, OSError, TypeError):
        parser.exit(2, "Historical research read blocked; verify current context, immutable input hash and explicit section. No evidence reading recorded.\n")
    finally:
        os.chdir(caller_cwd)


if __name__ == "__main__":
    main()
