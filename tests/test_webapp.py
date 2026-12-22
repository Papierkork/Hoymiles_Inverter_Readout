import json
import unittest

from refresh import RefreshCoordinator, normalize_reading


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class RefreshCoordinatorTests(unittest.TestCase):
    def test_first_refresh_reads_and_second_call_within_35_seconds_reuses_data(self):
        clock = FakeClock()
        calls = []

        def read():
            calls.append(clock())
            return {
                "device_serial_number": "4143A01C3D45",
                "dtu_power": 300,
                "dtu_daily_energy": 74,
                "sgs_data": [],
                "pv_data": [],
            }

        coordinator = RefreshCoordinator(read, minimum_interval=35, clock=clock)
        first = coordinator.refresh()
        second = coordinator.refresh()

        self.assertEqual(first["reading"], second["reading"])
        self.assertEqual(first["status"], "ok")
        self.assertEqual(second["status"], "cached")
        self.assertEqual(calls, [1000.0])

    def test_refresh_after_35_seconds_reads_again(self):
        clock = FakeClock()
        calls = []

        def read():
            calls.append(clock())
            return {
                "dtu_power": len(calls) * 10,
                "dtu_daily_energy": 74,
                "sgs_data": [],
                "pv_data": [],
            }

        coordinator = RefreshCoordinator(read, minimum_interval=35, clock=clock)
        coordinator.refresh()
        clock.now += 34.9
        coordinator.refresh()
        clock.now += 0.1
        coordinator.refresh()

        self.assertEqual(calls, [1000.0, 1035.0])

    def test_failed_refresh_returns_cached_reading_with_stale_status(self):
        clock = FakeClock()
        should_fail = [False]

        def read():
            if should_fail[0]:
                raise OSError("Wi-Fi unreachable")
            return {
                "dtu_power": 300,
                "dtu_daily_energy": 74,
                "sgs_data": [],
                "pv_data": [],
            }

        coordinator = RefreshCoordinator(read, minimum_interval=35, clock=clock)
        coordinator.refresh()
        should_fail[0] = True
        clock.now += 35
        result = coordinator.refresh()

        self.assertEqual(result["power_w"], 30.0)
        self.assertEqual(result["daily_energy_wh"], 74)
        self.assertEqual(result["status"], "stale")
        self.assertIn("Wi-Fi unreachable", result["message"])

    def test_throttled_refresh_after_failure_keeps_unreachable_message(self):
        clock = FakeClock()
        calls = []

        def read():
            calls.append(1)
            raise RuntimeError("inverter unreachable")

        coordinator = RefreshCoordinator(read, minimum_interval=35, clock=clock)
        first = coordinator.refresh()
        clock.now += 10
        second = coordinator.refresh()

        self.assertEqual(first["status"], "unavailable")
        self.assertEqual(second["status"], "cached")
        self.assertIn("inverter unreachable", second["message"])
        self.assertIn("try again in 25 seconds.", second["message"])
        self.assertEqual(len(calls), 1)

    def test_failed_first_refresh_has_no_cached_reading(self):
        def read():
            raise OSError("Wi-Fi unreachable")

        coordinator = RefreshCoordinator(read, minimum_interval=35, clock=FakeClock())
        result = coordinator.refresh()

        self.assertEqual(result["status"], "unavailable")
        self.assertIsNone(result["reading"])

    def test_snapshot_is_loaded_from_disk_without_reading_inverter(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            snapshot = Path(directory) / "last-reading.json"
            snapshot.write_text(json.dumps({
                "reading": {"power_w": 30.0, "daily_energy_wh": 74},
                "last_successful_update": 1234.0,
                "last_attempt": 1000.0,
            }))
            calls = []
            coordinator = RefreshCoordinator(lambda: calls.append(1), snapshot_path=snapshot)
            result = coordinator.snapshot()

        self.assertEqual(calls, [])
        self.assertEqual(result["power_w"], 30.0)
        self.assertEqual(result["status"], "ok")

    def test_snapshot_restart_still_enforces_refresh_interval(self):
        import tempfile
        from pathlib import Path

        clock = FakeClock()
        clock.now = 1_700_000_000.0
        with tempfile.TemporaryDirectory() as directory:
            snapshot = Path(directory) / "last-reading.json"
            snapshot.write_text(json.dumps({
                "reading": {"power_w": 30.0, "daily_energy_wh": 74},
                "last_successful_update": clock.now,
                "last_attempt": clock.now,
            }))
            calls = []
            coordinator = RefreshCoordinator(
                lambda: calls.append(1), clock=clock, snapshot_path=snapshot
            )
            result = coordinator.refresh()

        self.assertEqual(calls, [])
        self.assertEqual(result["status"], "cached")

    def test_concurrent_refreshes_share_one_inverter_request(self):
        import threading

        started = threading.Event()
        release = threading.Event()
        calls = []

        def read():
            calls.append(1)
            started.set()
            release.wait(2)
            return {
                "dtu_power": 300,
                "dtu_daily_energy": 74,
                "sgs_data": [],
                "pv_data": [],
            }

        coordinator = RefreshCoordinator(read, minimum_interval=35, clock=FakeClock())
        results = []
        threads = [threading.Thread(target=lambda: results.append(coordinator.refresh())) for _ in range(2)]
        threads[0].start()
        self.assertTrue(started.wait(1))
        threads[1].start()
        release.set()
        for thread in threads:
            thread.join(2)

        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results), 2)


class NormalizeReadingTests(unittest.TestCase):
    def test_library_camel_case_json_is_normalized(self):
        raw = {
            "deviceSerialNumber": "4143A01C3D45",
            "dtuPower": "300",
            "dtuDailyEnergy": "74",
            "sgsData": [{
                "voltage": 2308, "frequency": 5001, "activePower": 300,
                "current": 13, "powerFactor": 1000, "temperature": 92,
            }],
            "pvData": [{
                "portNumber": 1, "voltage": 428, "current": 36, "power": 154,
                "energyTotal": 151912, "energyDaily": 35,
            }],
        }

        reading = normalize_reading(raw)

        self.assertEqual(reading["device_serial_number"], "4143A01C3D45")
        self.assertEqual(reading["power_w"], 30.0)
        self.assertEqual(reading["daily_energy_wh"], 74)
        self.assertEqual(reading["total_energy_wh"], 151912)
        self.assertEqual(reading["grid"]["voltage_v"], 230.8)
        self.assertEqual(reading["grid"]["power_factor"], 1.0)
        self.assertEqual(reading["grid"]["temperature_c"], 9.2)
        self.assertEqual(reading["pv"][0]["power_w"], 15.4)

    def test_scales_power_voltage_current_and_preserves_energy_wh(self):
        raw = {
            "dtu_power": 300,
            "dtu_daily_energy": 74,
            "sgs_data": [{
                "voltage": 2308,
                "frequency": 5001,
                "active_power": 300,
                "current": 13,
                "power_factor": 1000,
                "temperature": 92,
            }],
            "pv_data": [{
                "port_number": 1,
                "voltage": 428,
                "current": 36,
                "power": 154,
                "energy_total": 151912,
                "energy_daily": 35,
            }],
        }

        reading = normalize_reading(raw)

        self.assertEqual(reading["power_w"], 30.0)
        self.assertEqual(reading["daily_energy_wh"], 74)
        self.assertEqual(reading["grid"]["voltage_v"], 230.8)
        self.assertEqual(reading["grid"]["frequency_hz"], 50.01)
        self.assertEqual(reading["grid"]["current_a"], 0.13)
        self.assertEqual(reading["pv"][0]["power_w"], 15.4)
        self.assertEqual(reading["pv"][0]["total_energy_wh"], 151912)


if __name__ == "__main__":
    unittest.main()
