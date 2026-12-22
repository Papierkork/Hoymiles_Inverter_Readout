"""Regression tests for issues found during independent pre-commit review."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import urlopen

from production import ProductionStore
from refresh import RefreshCoordinator
from sampler import ProductionSampler
from webapp import create_server


class RollupReviewRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = ProductionStore(Path(self.tmp.name) / "history.db")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def seed_hour(self, start):
        for offset in range(0, 3600, 180):
            self.store.record(600.0, 0, start + offset)

    def test_late_closing_sample_updates_hour_before_raw_prune(self):
        start = 1_800_000_000
        start -= start % 3600
        self.seed_hour(start)
        self.store.rollup_closed_hours(start + 3600)
        self.assertAlmostEqual(self.store.hourly_history()[0]["energy_wh"], 570.0)

        self.store.record(600.0, 0, start + 3600)
        self.store.rollup_closed_hours(start + 3600)
        row = self.store.hourly_history()[0]
        self.assertAlmostEqual(row["energy_wh"], 600.0)
        self.assertEqual(row["coverage_seconds"], 3600)

    def test_zero_epoch_is_accepted(self):
        self.assertEqual(self.store.rollup_closed_hours(0), [])

    def test_non_numeric_power_has_consistent_validation_error(self):
        with self.assertRaises(ValueError):
            self.store.record([], 0, 1000)

    def test_truncation_dry_run_supports_uri_special_characters(self):
        from truncate_history import truncate_history
        directory = Path(self.tmp.name) / "db #1?"
        directory.mkdir()
        db = directory / "history#1?.db"
        store = ProductionStore(db)
        store.record(600.0, 0, 1_800_000_000)
        store.close()
        result = truncate_history(db, 30, now=1_800_000_000)
        self.assertTrue(result["dry_run"])

    def test_existing_schema_migrates_without_losing_history(self):
        self.store.close()
        import sqlite3
        conn = sqlite3.connect(self.store.database_path)
        try:
            conn.execute("ALTER TABLE production_hourly RENAME TO production_hourly_new")
            conn.execute(
                "CREATE TABLE production_hourly ("
                "hour_start_utc INTEGER PRIMARY KEY,energy_wh REAL NOT NULL,"
                "coverage_seconds INTEGER NOT NULL,sample_count INTEGER NOT NULL,"
                "updated_at_utc REAL NOT NULL)"
            )
            conn.execute(
                "INSERT INTO production_hourly SELECT hour_start_utc,energy_wh,"
                "coverage_seconds,sample_count,updated_at_utc FROM production_hourly_new"
            )
            conn.execute("DROP TABLE production_hourly_new")
            conn.execute(
                "INSERT INTO production_hourly"
                " (hour_start_utc,energy_wh,coverage_seconds,sample_count,updated_at_utc)"
                " VALUES (3600,600,3600,20,7200)"
            )
            conn.commit()
        finally:
            conn.close()
        migrated = ProductionStore(self.store.database_path)
        try:
            self.assertEqual(migrated.hourly_history()[0]["energy_wh"], 600.0)
            columns = {row[1] for row in migrated._conn.execute(
                "PRAGMA table_info(production_hourly)")}
            self.assertIn("raw_retained", columns)
        finally:
            migrated.close()
        self.store = ProductionStore(self.store.database_path)

    def test_isolated_old_sample_is_pruned_without_inventing_energy(self):
        start = 1_800_000_000
        start -= start % 3600
        self.store.record(600.0, 0, start)
        deleted = self.store.prune_raw_samples(
            start + 49 * 3600, retention_seconds=48 * 3600
        )
        self.assertEqual(deleted, 1)
        self.assertEqual(self.store.day_series(start), [])
        self.assertEqual(self.store.hourly_history(), [])

    def test_failed_rollup_does_not_finalize_hour(self):
        start = 1_800_000_000
        start -= start % 3600
        self.seed_hour(start)
        self.store._conn.execute(
            "CREATE TRIGGER fail_hourly_write BEFORE INSERT ON production_hourly"
            " BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END"
        )
        with self.assertRaises(Exception):
            self.store.rollup_closed_hours(start + 3600)
        self.store._conn.execute("DROP TRIGGER fail_hourly_write")
        self.store.record(600.0, 0, start + 3600)
        self.store.rollup_closed_hours(start + 3600)
        self.assertAlmostEqual(self.store.hourly_history()[0]["energy_wh"], 600.0)


class ReadOnlyApiReviewTests(unittest.TestCase):
    def test_get_production_does_not_mutate_store(self):
        class Store:
            def day_series(self, *args, **kwargs):
                return []

            def hourly_history(self, *args, **kwargs):
                return []

            def history_bounds(self, *args, **kwargs):
                return (None, None)

            def rollup_closed_hours(self, *args, **kwargs):
                raise AssertionError("GET must not roll up")

            def prune_raw_samples(self, *args, **kwargs):
                raise AssertionError("GET must not prune")

        coordinator = RefreshCoordinator(lambda: {}, minimum_interval=35)
        server = create_server(coordinator, "127.0.0.1", 0, production_store=Store())
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = "http://127.0.0.1:%d" % server.server_port
            for path in ("/api/production?view=day", "/api/production?view=hourly"):
                with urlopen(base + path, timeout=3) as response:
                    self.assertEqual(response.status, 200)
                    json.loads(response.read().decode())
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)


class SamplerReviewTests(unittest.TestCase):
    def test_invalid_interval_is_rejected(self):
        coordinator = RefreshCoordinator(lambda: {}, minimum_interval=35)
        store = ProductionStore(":memory:")
        try:
            for interval in (0, -1):
                with self.subTest(interval=interval):
                    with self.assertRaises(ValueError):
                        ProductionSampler(coordinator, store, interval)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
