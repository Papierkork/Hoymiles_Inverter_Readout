"""Calendar date-range filtering and history bounds for ProductionStore.

Tests are written against the specified contract:

* hourly_history(*, tz='Europe/Berlin', limit=None, start_date=None, end_date=None)
  filters inclusively by Europe/Berlin calendar date. An hourly row is
  included when its fixed UTC hour start falls in
  [local start_date midnight, local end_date+1day midnight).
  Malformed or reversed ranges raise ValueError.
* history_bounds(tz='Europe/Berlin') returns (earliest, latest) local ISO
  dates from production_hourly, or (None, None) for an empty database.
"""

import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from production import ProductionStore  # noqa: E402

BERLIN = ZoneInfo("Europe/Berlin")


def local_epoch(year, month, day, hour, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=BERLIN).timestamp()


def utc_epoch(year, month, day, hour, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp()


def record_hour(store, start_epoch, power=600.0, daily=100):
    """Record every 3 minutes from start_epoch through start+60min inclusive."""
    t = start_epoch
    while t < start_epoch + 3600 or t == start_epoch + 3600:
        store.record(power, daily, t)
        t += 180


class CalendarBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "hoymiles.db"

    def tearDown(self):
        self.tmp.cleanup()
        import gc
        gc.collect()

    def insert_hourly(self, store, hour_start_utc, energy_wh=600.0):
        """Insert one production_hourly row directly (hour_start is a UTC epoch)."""
        conn = sqlite3.connect(store.database_path)
        try:
            conn.execute(
                "INSERT INTO production_hourly"
                " (hour_start_utc, energy_wh, coverage_seconds, sample_count, updated_at_utc)"
                " VALUES (?, ?, 3600, 20, ?)",
                (int(hour_start_utc), energy_wh, float(hour_start_utc)),
            )
            conn.commit()
        finally:
            conn.close()

    def seed_june_days(self, store):
        """One hour per local day 2026-06-09..2026-06-13 at 10:00 local."""
        for day in (9, 10, 11, 12, 13):
            self.insert_hourly(store, local_epoch(2026, 6, day, 10))

    # --- inclusive start/end -------------------------------------------------

    def test_range_is_inclusive_of_both_start_and_end_days(self):
        store = ProductionStore(self.db)
        self.seed_june_days(store)
        result = store.hourly_history(start_date="2026-06-10", end_date="2026-06-12")
        store.close()
        self.assertEqual(
            [r["hour_start_iso"] for r in result],
            ["2026-06-10T10:00:00+02:00",
             "2026-06-11T10:00:00+02:00",
             "2026-06-12T10:00:00+02:00"],
        )

    def test_single_day_range_includes_that_day_only(self):
        store = ProductionStore(self.db)
        self.seed_june_days(store)
        result = store.hourly_history(start_date="2026-06-11", end_date="2026-06-11")
        store.close()
        self.assertEqual([r["hour_start_iso"] for r in result],
                         ["2026-06-11T10:00:00+02:00"])

    def test_day_boundaries_first_and_last_hour_of_end_day_included(self):
        store = ProductionStore(self.db)
        self.insert_hourly(store, local_epoch(2026, 6, 9, 23))   # day before start
        self.insert_hourly(store, local_epoch(2026, 6, 10, 0))   # first hour, start day
        self.insert_hourly(store, local_epoch(2026, 6, 10, 23))  # last hour, start day
        self.insert_hourly(store, local_epoch(2026, 6, 11, 23))  # last hour, end day
        self.insert_hourly(store, local_epoch(2026, 6, 12, 0))   # first hour, day after end
        result = store.hourly_history(start_date="2026-06-10", end_date="2026-06-11")
        store.close()
        self.assertEqual(
            [r["hour_start_iso"] for r in result],
            ["2026-06-10T00:00:00+02:00",
             "2026-06-10T23:00:00+02:00",
             "2026-06-11T23:00:00+02:00"],
        )

    def test_start_date_only_filters_from_that_day_onwards(self):
        store = ProductionStore(self.db)
        self.seed_june_days(store)
        result = store.hourly_history(start_date="2026-06-12")
        store.close()
        self.assertEqual([r["hour_start_iso"] for r in result],
                         ["2026-06-12T10:00:00+02:00",
                          "2026-06-13T10:00:00+02:00"])

    def test_end_date_only_filters_through_that_day(self):
        store = ProductionStore(self.db)
        self.seed_june_days(store)
        result = store.hourly_history(end_date="2026-06-10")
        store.close()
        self.assertEqual([r["hour_start_iso"] for r in result],
                         ["2026-06-09T10:00:00+02:00",
                          "2026-06-10T10:00:00+02:00"])

    def test_range_with_no_rows_returns_empty_list(self):
        store = ProductionStore(self.db)
        self.seed_june_days(store)
        self.assertEqual(
            store.hourly_history(start_date="2026-07-01", end_date="2026-07-02"), [])
        store.close()

    def test_no_dates_returns_all_rows_in_ascending_order(self):
        store = ProductionStore(self.db)
        self.seed_june_days(store)
        result = store.hourly_history()
        store.close()
        self.assertEqual(len(result), 5)
        starts = [r["hour_start_utc"] for r in result]
        self.assertEqual(starts, sorted(starts))

    def test_range_via_rollup_integration(self):
        store = ProductionStore(self.db)
        for day in (10, 11, 12):
            start = local_epoch(2026, 6, day, 10)
            record_hour(store, start)
            store.rollup_closed_hours(start + 3600)
        result = store.hourly_history(start_date="2026-06-11", end_date="2026-06-11")
        store.close()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["hour_start_iso"], "2026-06-11T10:00:00+02:00")
        self.assertAlmostEqual(result[0]["energy_wh"], 600.0)

    # --- validation ----------------------------------------------------------

    def test_reversed_range_raises_value_error(self):
        store = ProductionStore(self.db)
        with self.assertRaises(ValueError):
            store.hourly_history(start_date="2026-06-12", end_date="2026-06-10")
        store.close()

    def test_malformed_start_and_end_dates_raise_value_error(self):
        bad_values = [
            "2026-13-01", "2026-02-30", "2026-6-10", "10/06/2026",
            "2026-06-10T00:00:00", "", " 2026-06-10", "2026-06-10 ",
            "2026/06/10", "not-a-date", 20260610, 2026.0610,
        ]
        store = ProductionStore(self.db)
        for bad in bad_values:
            with self.subTest(start_date=bad):
                with self.assertRaises(ValueError):
                    store.hourly_history(start_date=bad)
            with self.subTest(end_date=bad):
                with self.assertRaises(ValueError):
                    store.hourly_history(end_date=bad)
        store.close()

    def test_malformed_date_raises_even_when_other_bound_is_valid(self):
        store = ProductionStore(self.db)
        with self.assertRaises(ValueError):
            store.hourly_history(start_date="2026-06-10", end_date="bogus")
        with self.assertRaises(ValueError):
            store.hourly_history(start_date="bogus", end_date="2026-06-10")
        store.close()

    # --- limit compatibility ---------------------------------------------------

    def test_limit_without_dates_still_returns_newest_hours_ascending(self):
        store = ProductionStore(self.db)
        self.seed_june_days(store)
        result = store.hourly_history(limit=2)
        store.close()
        self.assertEqual([r["hour_start_iso"] for r in result],
                         ["2026-06-12T10:00:00+02:00",
                          "2026-06-13T10:00:00+02:00"])

    def test_limit_applies_within_date_range(self):
        store = ProductionStore(self.db)
        self.seed_june_days(store)
        result = store.hourly_history(limit=2, start_date="2026-06-10",
                                      end_date="2026-06-12")
        store.close()
        self.assertEqual([r["hour_start_iso"] for r in result],
                         ["2026-06-11T10:00:00+02:00",
                          "2026-06-12T10:00:00+02:00"])

    def test_limit_larger_than_range_returns_whole_range(self):
        store = ProductionStore(self.db)
        self.seed_june_days(store)
        result = store.hourly_history(limit=99, start_date="2026-06-10",
                                      end_date="2026-06-11")
        store.close()
        self.assertEqual(len(result), 2)

    # --- DST boundaries --------------------------------------------------------

    def test_spring_forward_day_has_23_utc_hours(self):
        # 2026-03-29: local midnight CET = 2026-03-28 23:00 UTC; next local
        # midnight CEST = 2026-03-29 22:00 UTC. UTC hour starts in between: 23.
        store = ProductionStore(self.db)
        for hour in range(22, 24):  # Mar 28, 22:00 and 23:00 UTC (23:00 local = prev day)
            self.insert_hourly(store, utc_epoch(2026, 3, 28, hour))
        for hour in range(24):      # Mar 29, 00:00..23:00 UTC (23:00 UTC = next day)
            self.insert_hourly(store, utc_epoch(2026, 3, 29, hour))
        result = store.hourly_history(start_date="2026-03-29", end_date="2026-03-29")
        store.close()
        self.assertEqual(len(result), 23)
        self.assertEqual(result[0]["hour_start_iso"], "2026-03-29T00:00:00+01:00")
        self.assertEqual(result[1]["hour_start_iso"], "2026-03-29T01:00:00+01:00")
        self.assertEqual(result[2]["hour_start_iso"], "2026-03-29T03:00:00+02:00")
        self.assertEqual(result[-1]["hour_start_iso"], "2026-03-29T23:00:00+02:00")
        self.assertNotIn("2026-03-29T02:00:00+01:00",
                         [r["hour_start_iso"] for r in result])

    def test_fall_back_day_has_25_utc_hours(self):
        # 2026-10-25: local midnight CEST = 2026-10-24 22:00 UTC; next local
        # midnight CET = 2026-10-25 23:00 UTC. UTC hour starts in between: 25.
        store = ProductionStore(self.db)
        for hour in (21, 22, 23):  # Oct 24 UTC; 21:00 = Oct 24 23:00 local (prev day)
            self.insert_hourly(store, utc_epoch(2026, 10, 24, hour))
        for hour in range(24):      # Oct 25 UTC; 23:00 = Oct 26 00:00 local (next day)
            self.insert_hourly(store, utc_epoch(2026, 10, 25, hour))
        result = store.hourly_history(start_date="2026-10-25", end_date="2026-10-25")
        store.close()
        self.assertEqual(len(result), 25)
        self.assertEqual(result[0]["hour_start_iso"], "2026-10-25T00:00:00+02:00")
        self.assertEqual(result[-1]["hour_start_iso"], "2026-10-25T23:00:00+01:00")
        # Both occurrences of the repeated 02:00 local hour are present.
        repeated = [r["hour_start_iso"] for r in result
                    if r["hour_start_iso"].startswith("2026-10-25T02:00")]
        self.assertEqual(repeated, ["2026-10-25T02:00:00+02:00",
                                    "2026-10-25T02:00:00+01:00"])

    # --- history_bounds --------------------------------------------------------

    def test_history_bounds_empty_database(self):
        store = ProductionStore(self.db)
        self.assertEqual(store.history_bounds(), (None, None))
        self.assertEqual(store.history_bounds(tz="Europe/Berlin"), (None, None))
        store.close()

    def test_history_bounds_single_row(self):
        store = ProductionStore(self.db)
        self.insert_hourly(store, local_epoch(2026, 6, 10, 10))
        self.assertEqual(store.history_bounds(), ("2026-06-10", "2026-06-10"))
        store.close()

    def test_history_bounds_returns_earliest_and_latest_local_dates(self):
        store = ProductionStore(self.db)
        self.seed_june_days(store)
        self.assertEqual(store.history_bounds(), ("2026-06-09", "2026-06-13"))
        store.close()

    def test_history_bounds_uses_local_not_utc_dates(self):
        # 2026-03-28 22:00 UTC = 2026-03-28 23:00 CET; 2026-03-29 22:00 UTC
        # = 2026-03-30 00:00 CEST (UTC date differs from local date).
        store = ProductionStore(self.db)
        self.insert_hourly(store, utc_epoch(2026, 3, 28, 22))
        self.insert_hourly(store, utc_epoch(2026, 3, 29, 22))
        self.assertEqual(store.history_bounds(), ("2026-03-28", "2026-03-30"))
        store.close()

    def test_history_bounds_fall_back_uses_local_dates(self):
        # 2026-10-24 21:00 UTC = 2026-10-24 23:00 CEST;
        # 2026-10-25 22:00 UTC = 2026-10-25 23:00 CET.
        store = ProductionStore(self.db)
        self.insert_hourly(store, utc_epoch(2026, 10, 24, 21))
        self.insert_hourly(store, utc_epoch(2026, 10, 25, 22))
        self.assertEqual(store.history_bounds(), ("2026-10-24", "2026-10-25"))
        store.close()

    def test_history_bounds_honours_tz_argument(self):
        store = ProductionStore(self.db)
        self.insert_hourly(store, utc_epoch(2026, 3, 29, 22))
        self.assertEqual(store.history_bounds(tz="UTC"), ("2026-03-29", "2026-03-29"))
        self.assertEqual(store.history_bounds(tz="Europe/Berlin"),
                         ("2026-03-30", "2026-03-30"))
        store.close()


if __name__ == "__main__":
    unittest.main()
