"""Backfill daily K-line change_pct for active source-specific datasets.

Run from backend/:
  python3 -m scripts.backfill_kline_change_pct
  python3 -m scripts.backfill_kline_change_pct --apply --batch-codes 200
"""

from __future__ import annotations

import argparse
import logging
import os
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)

@dataclass(frozen=True)
class KlineChange:
    row_id: int
    change_pct: Optional[float]


def _calculated_changes(rows) -> list[KlineChange]:
    previous_close = None
    changes = []
    for row in rows:
        close = float(row.close) if row.close is not None else 0.0
        value = None if previous_close is None or previous_close <= 0 or close <= 0 else (
            (close - previous_close) / previous_close * 100
        )
        changes.append(KlineChange(row.id, value))
        previous_close = close if close > 0 else None
    return changes


def _active_datasets(db, source_prefixes: tuple[str, ...]) -> Iterator[tuple[str, str, str]]:
    from app.models.kline import StockKline

    rows = (
        db.query(
            StockKline.code,
            StockKline.adjustment_basis,
            StockKline.source_dataset_version,
        )
        .filter(
            StockKline.is_active.is_(True),
            StockKline.source.in_(source_prefixes),
        )
        .distinct()
        .order_by(
            StockKline.code,
            StockKline.adjustment_basis,
            StockKline.source_dataset_version,
        )
        .execution_options(include_inactive_klines=True)
        .yield_per(500)
    )
    yield from rows


def _backup_sqlite(backup_dir: str | None = None) -> str:
    from app.database import engine

    if engine.url.get_backend_name() != "sqlite" or not engine.url.database:
        raise RuntimeError("--apply only supports a file-backed SQLite database")
    db_path = str(engine.url.database)
    if not os.path.exists(db_path):
        raise RuntimeError("--apply requires an existing SQLite database")
    archive_dir = backup_dir or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "archive",
    )
    os.makedirs(archive_dir, exist_ok=True)
    path = os.path.join(
        archive_dir,
        f"pre_kline_change_pct_{datetime.now():%Y%m%d_%H%M%S}.db",
    )
    source = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    backup = sqlite3.connect(path)
    try:
        source.backup(backup)
    finally:
        backup.close()
        source.close()
    return path


def run(
    *,
    apply: bool,
    batch_codes: int,
    source_prefixes: tuple[str, ...],
    backup_dir: str | None = None,
) -> dict:
    from app.database import SessionLocal, init_db
    from app.models.kline import StockKline

    init_db()
    db = SessionLocal()
    scanned = changed = datasets = skipped_mixed_source = batches_committed = 0
    pending: list[dict] = []
    codes_in_batch = 0
    try:
        backup = _backup_sqlite(backup_dir) if apply else None
        for code, adjustment_basis, dataset_version in _active_datasets(db, source_prefixes):
            rows = (
                db.query(StockKline)
                .filter(
                    StockKline.code == code,
                    StockKline.adjustment_basis == adjustment_basis,
                    StockKline.source_dataset_version == dataset_version,
                    StockKline.is_active.is_(True),
                )
                .order_by(StockKline.date, StockKline.id)
                .execution_options(include_inactive_klines=True)
                .all()
            )
            if not rows:
                continue
            sources = {str(row.source or "") for row in rows}
            if len(sources) != 1 or not sources.issubset(source_prefixes):
                skipped_mixed_source += 1
                continue
            datasets += 1
            scanned += len(rows)
            for row, item in zip(rows, _calculated_changes(rows)):
                stored = row.change_pct
                if stored != item.change_pct:
                    changed += 1
                    if apply:
                        pending.append({"id": item.row_id, "change_pct": item.change_pct})
            codes_in_batch += 1
            if apply and codes_in_batch >= batch_codes:
                if pending:
                    db.bulk_update_mappings(StockKline, pending)
                    db.commit()
                    batches_committed += 1
                pending.clear()
                codes_in_batch = 0
        if apply and pending:
            db.bulk_update_mappings(StockKline, pending)
            db.commit()
            batches_committed += 1
        logger.info(
            "[%s] active datasets=%s rows=%s changes=%s",
            "apply" if apply else "dry-run", datasets, scanned, changed,
        )
        return {
            "datasets": datasets,
            "rows": scanned,
            "changes": changed,
            "skipped_mixed_source": skipped_mixed_source,
            "batches_committed": batches_committed,
            "backup": backup,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill active Tencent/Sina K-line daily changes")
    parser.add_argument("--apply", action="store_true", help="Write changes; default is dry-run")
    parser.add_argument(
        "--batch-codes", type=int, default=200,
        help="Active code/dataset sequences per commit",
    )
    args = parser.parse_args()
    if args.batch_codes < 1:
        parser.error("--batch-codes must be positive")
    run(
        apply=args.apply,
        batch_codes=args.batch_codes,
        source_prefixes=("tencent_unadjusted", "sina_unadjusted"),
    )


if __name__ == "__main__":
    main()
