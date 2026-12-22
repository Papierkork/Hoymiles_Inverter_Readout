import json
import threading
import unittest
from datetime import date, datetime, timezone
from urllib.error import HTTPError
from urllib.request import urlopen
from zoneinfo import ZoneInfo

from refresh import RefreshCoordinator
from webapp import create_server

BERLIN = ZoneInfo("Europe/Berlin")


def berlin_midnight_epoch(d):
    return datetime(d.year, d.month, d.day, tzinfo=BERLIN).timestamp()


class FakeProductionStore:
    """Stand-in for ProductionStore with the API promised by the parent agent."""

    def __init__(self, day_points=None, hourly_points=None):
        self.day_points = day_points if day_points is not None else []
        self.hourly_points = hourly_points if hourly_points is not None else []
        self.day_calls = []
        self.hourly_calls = 0

    def record_reading(self, power_w, daily_energy_wh, timestamp_epoch):
        pass

    def day_series(self, epoch, tz="Europe/Berlin"):
        self.day_calls.append((epoch, tz))
        return list(self.day_points)

    def hourly_history(self):
        self.hourly_calls += 1
        return list(self.hourly_points)

    def close(self):
        pass


class ProductionEndpointTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.fail = False

        def read():
            self.calls.append(1)
            if self.fail:
                raise RuntimeError("inverter unreachable")
            return {
                "device_serial_number": "4143A01C3D45",
                "dtu_power": 300,
                "dtu_daily_energy": 74,
                "sgs_data": [],
                "pv_data": [],
            }

        self.coordinator = RefreshCoordinator(read, minimum_interval=35)
        self.store = FakeProductionStore(
            day_points=[
                {"timestamp": 1000, "power_w": 100.0},
                {"timestamp": 1180, "power_w": None},
                {"timestamp": 1360, "power_w": 200.0},
            ],
            hourly_points=[
                {"hour_start": 3600, "energy_wh": 123.5,
                 "coverage_seconds": 1800, "sample_count": 10},
                {"hour_start": 7200, "energy_wh": 0.0,
                 "coverage_seconds": 0, "sample_count": 0},
            ],
        )
        self.server = create_server(
            self.coordinator, host="127.0.0.1", port=0,
            production_store=self.store,
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = "http://127.0.0.1:%d" % self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        import gc
        gc.collect()

    def get(self, path):
        try:
            with urlopen(self.base_url + path, timeout=3) as response:
                return response.status, json.loads(response.read().decode())
        except HTTPError as exc:
            body = exc.read().decode()
            exc.close()
            return exc.code, json.loads(body)

    def test_day_endpoint_returns_local_day_schema_and_berlin_midnight(self):
        d = date(2026, 12, 22)
        status, data = self.get("/api/production?view=day&date=2026-12-22")

        self.assertEqual(status, 200)
        self.assertEqual(data["view"], "day")
        self.assertEqual(data["date"], "2026-12-22")
        self.assertEqual(data["timezone"], "Europe/Berlin")
        self.assertEqual(data["interval_seconds"], 180)
        self.assertEqual(self.store.day_calls,
                         [(berlin_midnight_epoch(d), "Europe/Berlin")])
        self.assertEqual(data["points"], [
            {"timestamp": 1000, "power_w": 100.0},
            {"timestamp": 1180, "power_w": None},
            {"timestamp": 1360, "power_w": 200.0},
        ])

    def test_day_endpoint_defaults_to_today_in_berlin(self):
        status, data = self.get("/api/production?view=day")

        self.assertEqual(status, 200)
        expected = datetime.now(BERLIN).date().isoformat()
        self.assertEqual(data["date"], expected)
        self.assertEqual(self.store.day_calls[0][1], "Europe/Berlin")

    def test_day_gaps_are_not_zero_filled(self):
        status, data = self.get("/api/production?view=day&date=2026-12-22")
        self.assertEqual(status, 200)
        self.assertIsNone(data["points"][1]["power_w"])
        self.assertNotIn(0.0, [p["power_w"] for p in data["points"]])

    def test_hourly_endpoint_returns_rollup_schema(self):
        status, data = self.get("/api/production?view=hourly")

        self.assertEqual(status, 200)
        self.assertEqual(data["view"], "hourly")
        self.assertEqual(data["points"], [
            {"hour_start": 3600, "energy_wh": 123.5,
             "coverage_seconds": 1800, "sample_count": 10},
            {"hour_start": 7200, "energy_wh": 0.0,
             "coverage_seconds": 0, "sample_count": 0},
        ])
        # Calendar filtering defaults: unrestricted, bounds derived from
        # points because FakeProductionStore has no history_bounds().
        self.assertIsNone(data["from"])
        self.assertIsNone(data["to"])
        self.assertEqual(data["history_bounds"],
                         {"from": "1970-01-01", "to": "1970-01-01"})
        self.assertEqual(self.store.hourly_calls, 1)

    def test_production_endpoints_never_contact_inverter(self):
        self.get("/api/production?view=day&date=2026-12-22")
        self.get("/api/production?view=hourly")
        self.assertEqual(self.calls, [])

    def test_missing_view_is_400_json(self):
        status, data = self.get("/api/production")
        self.assertEqual(status, 400)
        self.assertIn("error", data)

    def test_unknown_view_is_400_json(self):
        status, data = self.get("/api/production?view=weekly")
        self.assertEqual(status, 400)
        self.assertIn("error", data)

    def test_invalid_dates_are_400_json(self):
        for bad in ("2026-13-40", "22-12-2026", "2026/12/22", "not-a-date", ""):
            with self.subTest(date=bad):
                status, data = self.get(
                    "/api/production?view=day&date=" + bad)
                self.assertEqual(status, 400)
                self.assertIn("error", data)

    def test_production_store_not_configured_returns_503(self):
        server = create_server(self.coordinator, host="127.0.0.1", port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = "http://127.0.0.1:%d" % server.server_port
            for path in ("/api/production?view=day", "/api/production?view=hourly"):
                with self.subTest(path=path):
                    try:
                        with urlopen(base + path, timeout=3) as response:
                            self.fail("expected 503, got %s" % response.status)
                    except HTTPError as exc:
                        body = exc.read().decode()
                        exc.close()
                        self.assertEqual(exc.code, 503)
                        self.assertIn("error", json.loads(body))
            # Page still works without a store.
            with urlopen(base + "/", timeout=3) as response:
                self.assertEqual(response.status, 200)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)


class ProductionPageTests(unittest.TestCase):
    def setUp(self):
        self.coordinator = RefreshCoordinator(lambda: {}, minimum_interval=35)
        self.server = create_server(self.coordinator, host="127.0.0.1", port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = "http://127.0.0.1:%d" % self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        import gc
        gc.collect()

    def test_page_has_local_svg_production_plot_controls(self):
        with urlopen(self.base_url + "/", timeout=3) as response:
            body = response.read().decode()
        self.assertIn('id="production-plot"', body)
        self.assertIn("Today (3 min)", body)
        self.assertIn("Hourly history", body)
        self.assertIn("No production data recorded yet.", body)
        self.assertIn("/api/production?view=day", body)
        self.assertIn("/api/production?view=hourly", body)
        self.assertIn("viewBox", body)
        self.assertIn("Power (W)", body)
        self.assertIn("Energy", body)
        self.assertIn("approximate", body.lower())
        self.assertIn("coverage", body.lower())
        self.assertIn("segments", body)  # gaps break the line into segments
        # Local-only: no external JS/CSS/fonts/network resources.
        self.assertNotIn("http://", body)
        self.assertNotIn("https://", body)
        self.assertNotIn("<script src", body)
        self.assertNotIn("<link", body)
        # Responsive, not a centered wrapper.
        self.assertNotIn("margin: 0 auto", body)
        self.assertNotIn("text-align: center", body)
        self.assertIn("width: 100%", body)

    def test_plot_refetched_only_after_successful_refresh(self):
        with urlopen(self.base_url + "/", timeout=3) as response:
            body = response.read().decode()
        self.assertIn("loadPlot()", body)
        self.assertIn("data.status === 'ok'", body)


class RealStoreShapeTests(unittest.TestCase):
    """The concurrent production.py returns ISO strings in timestamp/hour_start
    and epochs only in *_utc fields; endpoints must translate those."""

    def setUp(self):
        self.coordinator = RefreshCoordinator(lambda: {}, minimum_interval=35)

        class RealShapeStore:
            def day_series(self, epoch, tz="Europe/Berlin"):
                base = berlin_midnight_epoch(date(2026, 12, 22))
                return [
                    {"timestamp": datetime.fromtimestamp(base, BERLIN).isoformat(),
                     "local_timestamp": datetime.fromtimestamp(base, BERLIN).isoformat(),
                     "bucket_start": datetime.fromtimestamp(base, BERLIN).isoformat(),
                     "bucket_start_utc": base, "timestamp_utc": base,
                     "power_w": 42.0, "daily_energy_wh": 1, "sampled_at_utc": base},
                    {"timestamp": datetime.fromtimestamp(base + 180, BERLIN).isoformat(),
                     "bucket_start_utc": base + 180, "timestamp_utc": base + 180,
                     "power_w": 84.0, "daily_energy_wh": 2, "sampled_at_utc": base + 180},
                ]

            def hourly_history(self, *, tz="Europe/Berlin", limit=None):
                return [{"hour_start_utc": 3600,
                         "hour_start": datetime.fromtimestamp(3600, BERLIN).isoformat(),
                         "hour_start_iso": datetime.fromtimestamp(3600, BERLIN).isoformat(),
                         "energy_wh": 10.0, "coverage_seconds": 180,
                         "sample_count": 1, "updated_at_utc": 3600}]

        self.server = create_server(self.coordinator, host="127.0.0.1", port=0,
                                    production_store=RealShapeStore())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = "http://127.0.0.1:%d" % self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        import gc
        gc.collect()

    def get(self, path):
        with urlopen(self.base_url + path, timeout=3) as response:
            return response.status, json.loads(response.read().decode())

    def test_day_iso_timestamps_become_epoch_numbers(self):
        base = berlin_midnight_epoch(date(2026, 12, 22))
        status, data = self.get("/api/production?view=day&date=2026-12-22")
        self.assertEqual(status, 200)
        self.assertEqual(data["points"], [
            {"timestamp": base, "power_w": 42.0},
            {"timestamp": base + 180, "power_w": 84.0},
        ])

    def test_hourly_iso_hour_start_becomes_epoch_number(self):
        status, data = self.get("/api/production?view=hourly")
        self.assertEqual(status, 200)
        self.assertEqual(data["points"], [
            {"hour_start": 3600, "energy_wh": 10.0,
             "coverage_seconds": 180, "sample_count": 1},
        ])


if __name__ == "__main__":
    unittest.main()
