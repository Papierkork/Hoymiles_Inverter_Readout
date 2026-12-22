"""Safely truncate Hoymiles production history older than N local days.

Usage::

    .venv/bin/python truncate_history.py --keep-days 30            # dry run
    .venv/bin/python truncate_history.py --keep-days 30 --yes      # delete

The cutoff is local midnight in ``Europe/Berlin`` exactly ``--keep-days``
calendar days before today (local), so the current local day is always
retained. Deletion is time-based, never "newest N rows". Without ``--yes``
nothing is changed (the database is opened read-only) and the exact planned
deletion counts are printed. With ``--yes`` both tables are deleted in one
transaction. Back up the database before running with ``--yes``.
"""

import argparse
import sqlite3
import sys
import time
from datetime import datetime, time as dt_time, timedelta
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

DEFAULT_TIMEZONE = "Europe/Berlin"
DEFAULT_DATABASE = Path(__file__).resolve().parent / "data" / "hoymiles.db"


def compute_cutoff_epoch(now, keep_days, tz="Europe/Berlin"):
    """Local-midnight epoch at the start of the ``keep_days``-day window ending today.

    ``keep_days=1`` keeps only the current local day; ``keep_days=7`` keeps
    today plus the preceding six calendar days.
    """
    tzinfo = ZoneInfo(tz)
    cutoff_date = datetime.fromtimestamp(float(now), tzinfo).date() - timedelta(days=int(keep_days) - 1)
    return datetime.combine(cutoff_date, dt_time.min, tzinfo=tzinfo).timestamp()


def _positive_int(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--keep-days must be a positive integer, got {value!r}")
    if number <= 0:
        raise argparse.ArgumentTypeError("--keep-days must be a positive integer")
    return number


def _table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _planned_counts(db_path, cutoff):
    if not Path(db_path).exists():
        return 0, 0
    conn = sqlite3.connect(
        "file:" + quote(Path(db_path).absolute().as_posix(), safe="/") + "?mode=ro",
        uri=True,
    )
    try:
        samples = hourly = 0
        if _table_exists(conn, "production_samples"):
            samples = conn.execute(
                "SELECT COUNT(*) FROM production_samples WHERE timestamp_utc < ?", (cutoff,)
            ).fetchone()[0]
        if _table_exists(conn, "production_hourly"):
            hourly = conn.execute(
                "SELECT COUNT(*) FROM production_hourly WHERE hour_start_utc < ?", (cutoff,)
            ).fetchone()[0]
        return samples, hourly
    finally:
        conn.close()


def truncate_history(database, keep_days, now=None, *, yes=False, tz="Europe/Berlin"):
    """Plan (``yes=False``) or execute (``yes=True``) truncation.

    Returns ``{"cutoff_epoch", "cutoff_iso", "samples", "hourly", "dry_run"}``
    with the counts that were planned (dry run) or deleted (confirmed).
    """
    if now is None:
        now = time.time()
    keep_days = _positive_int(str(keep_days))
    cutoff = compute_cutoff_epoch(now, keep_days, tz=tz)
    if not yes:
        samples, hourly = _planned_counts(database, cutoff)
        return {
            "cutoff_epoch": cutoff,
            "cutoff_iso": datetime.fromtimestamp(cutoff, ZoneInfo(tz)).isoformat(),
            "samples": samples,
            "hourly": hourly,
            "dry_run": True,
        }
    if not Path(database).exists():
        raise FileNotFoundError(f"database does not exist: {database}")
    conn = sqlite3.connect(str(database), isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            samples = conn.execute(
                "DELETE FROM production_samples WHERE timestamp_utc < ?", (cutoff,)
            ).rowcount if _table_exists(conn, "production_samples") else 0
            hourly = conn.execute(
                "DELETE FROM production_hourly WHERE hour_start_utc < ?", (cutoff,)
            ).rowcount if _table_exists(conn, "production_hourly") else 0
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return {
        "cutoff_epoch": cutoff,
        "cutoff_iso": datetime.fromtimestamp(cutoff, ZoneInfo(tz)).isoformat(),
        "samples": samples,
        "hourly": hourly,
        "dry_run": False,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Delete production history older than --keep-days local days "
        "(Europe/Berlin). Dry run unless --yes is given.",
    )
    parser.add_argument(
        "--database",
        default=str(DEFAULT_DATABASE),
        help="SQLite database path (default: %(default)s)",
    )
    parser.add_argument(
        "--keep-days",
        required=True,
        type=_positive_int,
        help="Keep this many local calendar days, including today",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Actually delete; without this flag only planned counts are printed",
    )
    args = parser.parse_args(argv)

    cutoff = compute_cutoff_epoch(time.time(), args.keep_days)
    print(f"Cutoff: {datetime.fromtimestamp(cutoff, ZoneInfo(DEFAULT_TIMEZONE)).isoformat()} "
          f"(epoch {cutoff:.0f}, Europe/Berlin local midnight)")
    print(f"Backup suggestion: cp {args.database} {args.database}.bak-before-truncate")
    try:
        result = truncate_history(args.database, args.keep_days, yes=args.yes)
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except sqlite3.Error as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if result["dry_run"]:
        print("Dry run: no changes made.")
        print(f"Planned deletions: production_samples: {result['samples']}, "
              f"production_hourly: {result['hourly']}")
        print("Re-run with --yes to delete these rows.")
    else:
        print(f"Deleted production_samples: {result['samples']}")
        print(f"Deleted production_hourly: {result['hourly']}")
        print("Transaction committed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
