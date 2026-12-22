import tempfile
import threading
import unittest
from pathlib import Path

from production import ProductionStore
from refresh import RefreshCoordinator
from sampler import ProductionSampler


class ProductionSamplerTests(unittest.TestCase):
    def test_manual_and_automatic_successes_share_store_and_throttle(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ProductionStore(Path(directory) / "production.db")
            clock_values = iter([1000.0, 1001.0])
            calls = []

            def read():
                calls.append(1)
                return {"dtu_power": 600, "dtu_daily_energy": 10,
                        "sgs_data": [], "pv_data": []}

            coordinator = RefreshCoordinator(
                read, minimum_interval=35, clock=lambda: next(clock_values)
            )
            sampler = ProductionSampler(coordinator, store, interval_seconds=180)
            first = coordinator.refresh()
            second = sampler.sample_once()
            sampler.close()
            points = store.day_series(1000)
            store.close()

            self.assertEqual(first["status"], "ok")
            self.assertEqual(second["status"], "cached")
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(points), 1)
            self.assertEqual(points[0]["power_w"], 60.0)

    def test_failed_sample_does_not_write_and_sampler_can_stop(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ProductionStore(Path(directory) / "production.db")

            def read():
                raise RuntimeError("inverter unreachable")

            coordinator = RefreshCoordinator(read, minimum_interval=35)
            sampler = ProductionSampler(coordinator, store, interval_seconds=0.01)
            sampler.start()
            sampler.close()
            self.assertEqual(store.day_series(), [])
            store.close()


if __name__ == "__main__":
    unittest.main()
