import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from production import ProductionStore  # noqa: E402
from truncate_history import compute_cutoff_epoch, main as truncate_main  # noqa: E402

BERLIN = ZoneInfo("Europe/Berlin")


def local_epoch(year, month, day, hour, minute=0, fold=0):
    return datetime(year, month, day, hour, minute, tzinfo=BERLIN, fold=fold).timestamp()


def utc_hour_start(epoch):
    return int(epoch // 3600 * 3600)


def record_hour(store, start_epoch, power=600.0, daily=100, end_inclusive=True):
    """Record every 3 minutes from start_epoch through start+60min inclusive."""
    epochs = []
    t = start_epoch
    while t < start_epoch + 3600 or (end_inclusive and t == start_epoch + 3600):
        epochs.append(t)
        t += 180
    for epoch in epochs:
        store.record(power, daily, epoch)
    return epochs


class ProductionStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "hoymiles.db"

    def tearDown(self):
        self.tmp.cleanup()
        import gc
        gc.collect()

    def test_schema_creation_is_safe_to_repeat_and_matches_spec(self):
        store = ProductionStore(self.db)
        store.close()
        store = ProductionStore(self.db)  # restart: must not fail / lose schema
        try:
            conn = sqlite3.connect(self.db)
            try:
                sample_cols = [r[1] for r in conn.execute("PRAGMA table_info(production_samples)")]
                hourly_cols = [r[1] for r in conn.execute("PRAGMA table_info(production_hourly)")]
            finally:
                conn.close()
        finally:
            store.close()
        self.assertEqual(
            sample_cols,
            ["timestamp_utc", "power_w", "daily_energy_wh", "sampled_at_utc"],
        )
        self.assertEqual(
            hourly_cols,
            ["hour_start_utc", "energy_wh", "coverage_seconds", "sample_count", "updated_at_utc", "raw_retained"],
        )

    def test_record_buckets_to_three_minutes_and_is_idempotent_per_bucket(self):
        store = ProductionStore(self.db)
        first = store.record(600.0, 100, local_epoch(2026, 6, 10, 10, 1))
        second = store.record(999.0, 200, local_epoch(2026, 6, 10, 10, 2))
        series = store.day_series(local_epoch(2026, 6, 10, 12))
        store.close()
        self.assertEqual(first, local_epoch(2026, 6, 10, 10, 0))
        self.assertEqual(first, second)
        self.assertEqual(len(series), 1)
        self.assertEqual(series[0]["power_w"], 600.0)  # first reading in bucket wins
        self.assertEqual(series[0]["daily_energy_wh"], 100)
        self.assertEqual(series[0]["bucket_start_utc"], first)
        self.assertEqual(series[0]["timestamp"], first)  # numeric epoch, webapp-consumable
        self.assertEqual(series[0]["timestamp_iso"], "2026-06-10T10:00:00+02:00")
        self.assertEqual(series[0]["local_timestamp"], series[0]["timestamp_iso"])

    def test_record_rejects_missing_power(self):
        store = ProductionStore(self.db)
        with self.assertRaises(ValueError):
            store.record(None, 100, local_epoch(2026, 6, 10, 10, 0))
        store.close()

    def test_record_reading_accepts_normalized_dict(self):
        store = ProductionStore(self.db)
        bucket = store.record_reading(
            {"power_w": 42.0, "daily_energy_wh": 7}, local_epoch(2026, 6, 10, 9, 4)
        )
        # Scalar form matching the webapp integration's FakeProductionStore.
        bucket2 = store.record_reading(55.0, 8, local_epoch(2026, 6, 10, 9, 10))
        series = store.day_series(local_epoch(2026, 6, 10, 12))
        store.close()
        self.assertEqual(bucket, local_epoch(2026, 6, 10, 9, 3))
        self.assertEqual(bucket2, local_epoch(2026, 6, 10, 9, 9))
        self.assertEqual([r["power_w"] for r in series], [42.0, 55.0])

    def test_day_series_uses_local_day_across_spring_forward_dst(self):
        store = ProductionStore(self.db)
        store.record(100.0, 1, local_epoch(2026, 3, 28, 23, 30))  # previous local day
        store.record(200.0, 2, local_epoch(2026, 3, 29, 1, 30))   # CET, before jump
        store.record(300.0, 3, local_epoch(2026, 3, 29, 10, 0))   # CEST
        store.record(400.0, 4, local_epoch(2026, 3, 29, 23, 30))
        series = store.day_series(local_epoch(2026, 3, 29, 12))
        previous = store.day_series(local_epoch(2026, 3, 28, 12))
        store.close()
        self.assertEqual([r["power_w"] for r in series], [200.0, 300.0, 400.0])
        self.assertEqual(series[0]["timestamp_iso"], "2026-03-29T01:30:00+01:00")
        self.assertEqual(series[1]["timestamp_iso"], "2026-03-29T10:00:00+02:00")
        self.assertEqual([r["power_w"] for r in previous], [100.0])

    def test_day_series_includes_both_occurrences_on_fall_back_dst(self):
        store = ProductionStore(self.db)
        store.record(111.0, 1, local_epoch(2026, 10, 25, 2, 30, fold=0))  # CEST
        store.record(222.0, 2, local_epoch(2026, 10, 25, 2, 30, fold=1))  # CET
        series = store.day_series(local_epoch(2026, 10, 25, 12))
        store.close()
        self.assertEqual([r["power_w"] for r in series], [111.0, 222.0])
        self.assertEqual(series[0]["timestamp_iso"], "2026-10-25T02:30:00+02:00")
        self.assertEqual(series[1]["timestamp_iso"], "2026-10-25T02:30:00+01:00")
        self.assertNotEqual(series[0]["bucket_start_utc"], series[1]["bucket_start_utc"])

    def test_constant_600w_for_one_hour_is_600_wh_trapezoidal(self):
        store = ProductionStore(self.db)
        record_hour(store, local_epoch(2026, 6, 10, 10, 0))
        store.rollup_closed_hours(local_epoch(2026, 6, 10, 11, 0))
        history = store.hourly_history()
        store.close()
        self.assertEqual(len(history), 1)
        row = history[0]
        self.assertAlmostEqual(row["energy_wh"], 600.0)
        self.assertEqual(row["coverage_seconds"], 3600)
        self.assertEqual(row["sample_count"], 20)  # 10:00..10:57; 11:00 closes last trapezoid
        self.assertEqual(row["hour_start_utc"], local_epoch(2026, 6, 10, 10, 0))
        self.assertEqual(row["hour_start"], local_epoch(2026, 6, 10, 10, 0))  # numeric
        self.assertEqual(row["hour_start_iso"], "2026-06-10T10:00:00+02:00")

    def test_trapezoidal_integration_is_not_an_average(self):
        store = ProductionStore(self.db)
        start = local_epoch(2026, 6, 10, 10, 0)
        store.record(0.0, 0, start)
        store.record(300.0, 0, start + 180)
        store.record(0.0, 0, start + 360)
        store.rollup_closed_hours(local_epoch(2026, 6, 10, 11, 0))
        row = store.hourly_history()[0]
        store.close()
        # Two 3-minute trapezoids: (0+300)/2*180/3600 + (300+0)/2*180/3600 = 15 Wh.
        self.assertAlmostEqual(row["energy_wh"], 15.0)
        self.assertEqual(row["coverage_seconds"], 360)
        self.assertEqual(row["sample_count"], 3)

    def test_gap_over_six_minutes_is_not_bridged(self):
        store = ProductionStore(self.db)
        start = local_epoch(2026, 6, 10, 10, 0)
        store.record(600.0, 0, start)
        store.record(600.0, 0, start + 180)
        store.record(600.0, 0, start + 900)   # 12-minute gap
        store.record(600.0, 0, start + 3600)  # 45-minute gap
        store.rollup_closed_hours(local_epoch(2026, 6, 10, 11, 0))
        row = store.hourly_history()[0]
        store.close()
        self.assertAlmostEqual(row["energy_wh"], 30.0)  # only first 3-minute trapezoid
        self.assertEqual(row["coverage_seconds"], 180)
        self.assertEqual(row["sample_count"], 3)  # 11:00 sample belongs to the next hour

    def test_gap_of_exactly_six_minutes_is_bridged(self):
        store = ProductionStore(self.db)
        start = local_epoch(2026, 6, 10, 10, 0)
        store.record(600.0, 0, start)
        store.record(600.0, 0, start + 360)
        store.record(600.0, 0, start + 3600)
        store.rollup_closed_hours(local_epoch(2026, 6, 10, 11, 0))
        row = store.hourly_history()[0]
        store.close()
        self.assertAlmostEqual(row["energy_wh"], 60.0)
        self.assertEqual(row["coverage_seconds"], 360)

    def test_rollup_includes_only_closed_hours(self):
        store = ProductionStore(self.db)
        record_hour(store, local_epoch(2026, 6, 10, 10, 0))
        store.record(600.0, 0, local_epoch(2026, 6, 10, 11, 3))
        self.assertEqual(store.rollup_closed_hours(local_epoch(2026, 6, 10, 10, 30)), [])
        self.assertEqual(store.hourly_history(), [])
        self.assertEqual(
            store.rollup_closed_hours(local_epoch(2026, 6, 10, 11, 0)),
            [local_epoch(2026, 6, 10, 10, 0)],
        )
        self.assertEqual(len(store.hourly_history()), 1)
        store.close()

    def test_rollup_is_idempotent_and_restart_safe(self):
        store = ProductionStore(self.db)
        record_hour(store, local_epoch(2026, 6, 10, 10, 0))
        now = local_epoch(2026, 6, 10, 11, 0)
        store.rollup_closed_hours(now)
        first = store.hourly_history()
        store.rollup_closed_hours(now)
        self.assertEqual(store.hourly_history(), first)
        store.close()
        reopened = ProductionStore(self.db)
        reopened.rollup_closed_hours(now)
        self.assertEqual(reopened.hourly_history(), first)
        reopened.close()

    def test_output_is_consumable_by_webapp_normalizers(self):
        from webapp import _normalize_day_points, _normalize_hourly_points

        store = ProductionStore(self.db)
        record_hour(store, local_epoch(2026, 6, 10, 10, 0))
        store.rollup_closed_hours(local_epoch(2026, 6, 10, 11, 0))
        day = _normalize_day_points(store.day_series(local_epoch(2026, 6, 10, 12)))
        hourly = _normalize_hourly_points(store.hourly_history())
        store.close()
        self.assertEqual(len(day), 21)
        self.assertEqual(day[0], {"timestamp": local_epoch(2026, 6, 10, 10, 0), "power_w": 600.0})
        self.assertEqual(len(hourly), 1)
        self.assertEqual(hourly[0]["hour_start"], local_epoch(2026, 6, 10, 10, 0))
        self.assertAlmostEqual(hourly[0]["energy_wh"], 600.0)
        self.assertEqual(hourly[0]["coverage_seconds"], 3600)
        self.assertEqual(hourly[0]["sample_count"], 20)

    def test_rollup_preserves_saved_history_after_raw_prune(self):
        store = ProductionStore(self.db)
        start = local_epoch(2026, 6, 10, 10, 0)
        record_hour(store, start)
        store.rollup_closed_hours(start + 3600)
        before = store.hourly_history()
        store.prune_raw_samples(start + 3 * 86400, retention_seconds=0)
        store.rollup_closed_hours(start + 3 * 86400)
        after = store.hourly_history()
        store.close()
        self.assertEqual(
            [(r["hour_start"], r["energy_wh"], r["coverage_seconds"], r["sample_count"]) for r in after],
            [(r["hour_start"], r["energy_wh"], r["coverage_seconds"], r["sample_count"]) for r in before],
        )

    def test_spring_forward_uses_fixed_utc_hours(self):
        store = ProductionStore(self.db)
        start = local_epoch(2026, 3, 29, 0, 0)
        for index in range(50):
            store.record(600.0, 0, start + index * 180)
        store.rollup_closed_hours(start + 6 * 3600)
        history = store.hourly_history()
        store.close()
        self.assertEqual(len(history), 3)
        self.assertEqual(history[0]["hour_start_iso"], "2026-03-29T00:00:00+01:00")
        self.assertEqual(history[1]["hour_start_iso"], "2026-03-29T01:00:00+01:00")
        self.assertEqual(history[2]["hour_start_iso"], "2026-03-29T03:00:00+02:00")
        self.assertAlmostEqual(history[0]["energy_wh"], 600.0)
        self.assertAlmostEqual(history[1]["energy_wh"], 600.0)
        self.assertAlmostEqual(history[2]["energy_wh"], 270.0)
        self.assertEqual(history[2]["coverage_seconds"], 1620)

    def test_prune_keeps_last_48h_raw_only_after_rollup(self):
        store = ProductionStore(self.db, raw_retention_seconds=48 * 3600)
        record_hour(store, local_epoch(2026, 1, 1, 10, 0))
        recent = local_epoch(2026, 1, 4, 10, 0)
        store.record(600.0, 0, local_epoch(2026, 1, 2, 10, 0))  # exactly at cutoff: kept
        store.record(600.0, 0, recent)
        deleted = store.prune_raw_samples(recent)
        self.assertGreaterEqual(deleted, 20)  # the whole old hour's raw rows
        self.assertEqual(store.day_series(local_epoch(2026, 1, 1, 12)), [])
        self.assertEqual(len(store.day_series(local_epoch(2026, 1, 2, 12))), 1)
        self.assertEqual(len(store.day_series(local_epoch(2026, 1, 4, 12))), 1)
        history = store.hourly_history()
        old = [r for r in history if r["hour_start_utc"] == local_epoch(2026, 1, 1, 10, 0)]
        self.assertEqual(len(old), 1)
        self.assertAlmostEqual(old[0]["energy_wh"], 600.0)
        store.close()


def _seed_truncation_db(path):
    """Raw + hourly rows at -10d, -7d, -1d relative to real local today."""
    today = datetime.now(BERLIN).date()
    def at(days_ago, hour):
        d = today - timedelta(days=days_ago)
        return datetime(d.year, d.month, d.day, hour, 0, tzinfo=BERLIN).timestamp()
    store = ProductionStore(path)
    for days_ago in (10, 7, 1, 0):
        store.record(600.0, 0, at(days_ago, 12))
    store.close()
    conn = sqlite3.connect(path)
    try:
        for days_ago in (10, 1):
            conn.execute(
                "INSERT INTO production_hourly(hour_start_utc, energy_wh, coverage_seconds, sample_count, updated_at_utc) VALUES (?, 600, 3600, 20, ?)",
                (at(days_ago, 10), at(days_ago, 12)),
            )
        conn.commit()
    finally:
        conn.close()


def _counts(path):
    conn = sqlite3.connect(path)
    try:
        samples = conn.execute("SELECT COUNT(*) FROM production_samples").fetchone()[0]
        hourly = conn.execute("SELECT COUNT(*) FROM production_hourly").fetchone()[0]
    finally:
        conn.close()
    return samples, hourly


class TruncateHistoryTests(unittest.TestCase):
    def test_cutoff_uses_local_calendar_days_across_dst(self):
        now = local_epoch(2026, 3, 30, 12, 0)
        self.assertEqual(compute_cutoff_epoch(now, 3), local_epoch(2026, 3, 28, 0, 0))

    def test_help_lists_required_options(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "truncate_history.py"), "--help"],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--keep-days", result.stdout)
        self.assertIn("--yes", result.stdout)

    def test_keep_days_is_required_and_must_be_positive(self):
        for extra in ([], ["--keep-days", "0"], ["--keep-days", "-3"]):
            result = subprocess.run(
                [sys.executable, str(ROOT / "truncate_history.py"),
                 "--database", "unused.db", *extra],
                capture_output=True, text=True,
            )
            self.assertNotEqual(result.returncode, 0, extra)

    def test_dry_run_reports_exact_counts_and_changes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "hoymiles.db"
            _seed_truncation_db(db)
            self.assertEqual(_counts(db), (4, 2))
            result = subprocess.run(
                [sys.executable, str(ROOT / "truncate_history.py"),
                 "--database", str(db), "--keep-days", "7"],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("production_samples: 2", result.stdout)
            self.assertIn("production_hourly: 1", result.stdout)
            self.assertIn("backup", result.stdout.lower())
            self.assertEqual(_counts(db), (4, 2))

    def test_yes_deletes_only_rows_older_than_cutoff_and_retains_current_day(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "hoymiles.db"
            _seed_truncation_db(db)
            result = subprocess.run(
                [sys.executable, str(ROOT / "truncate_history.py"),
                 "--database", str(db), "--keep-days", "7", "--yes"],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Deleted production_samples: 2", result.stdout)
            self.assertIn("Deleted production_hourly: 1", result.stdout)
            self.assertIn("backup", result.stdout.lower())
            self.assertEqual(_counts(db), (2, 1))
            # keep-days=1 retains today only (plus nothing older than yesterday midnight)
            result = subprocess.run(
                [sys.executable, str(ROOT / "truncate_history.py"),
                 "--database", str(db), "--keep-days", "1", "--yes"],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(_counts(db), (1, 0))

    def test_truncate_main_in_process_dry_run_then_yes(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "hoymiles.db"
            _seed_truncation_db(db)
            self.assertEqual(truncate_main(["--database", str(db), "--keep-days", "7"]), 0)
            self.assertEqual(_counts(db), (4, 2))
            self.assertEqual(truncate_main(["--database", str(db), "--keep-days", "7", "--yes"]), 0)
            self.assertEqual(_counts(db), (2, 1))


if __name__ == "__main__":
    unittest.main()
