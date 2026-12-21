import json
import unittest

from webapp import create_server
from refresh import RefreshCoordinator


class WebEndpointTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.fail = False

        def read():
            self.calls.append(1)
            if self.fail:
                raise OSError("Wi-Fi unreachable")
            return {
                "device_serial_number": "4143A01C3D45",
                "dtu_power": 300,
                "dtu_daily_energy": 74,
                "sgs_data": [{
                    "voltage": 2308, "frequency": 5001, "active_power": 300,
                    "current": 13, "power_factor": 1000, "temperature": 92,
                }],
                "pv_data": [],
            }

        self.coordinator = RefreshCoordinator(read, minimum_interval=35)
        self.server = create_server(self.coordinator, host="127.0.0.1", port=0)
        self.thread = __import__("threading").Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = "http://127.0.0.1:%d" % self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def get(self, path):
        from urllib.request import urlopen
        with urlopen(self.base_url + path, timeout=3) as response:
            return response.status, response.read().decode()

    def post_refresh(self):
        from urllib.request import Request, urlopen
        request = Request(self.base_url + "/api/refresh", data=b"", method="POST")
        with urlopen(request, timeout=5) as response:
            return response.status, response.read().decode()

    def test_index_does_not_contact_inverter_and_contains_refresh_control(self):
        from urllib.request import Request, urlopen
        request = Request(self.base_url + "/", method="HEAD")
        with urlopen(request, timeout=3) as response:
            self.assertEqual(response.status, 200)
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertEqual(self.calls, [])
        self.assertIn("Refresh", body)
        self.assertIn("/api/refresh", body)

    def test_refresh_returns_normalized_reading(self):
        status, body = self.post_refresh()
        data = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["power_w"], 30.0)
        self.assertEqual(data["daily_energy_wh"], 74)
        self.assertEqual(len(self.calls), 1)

    def test_failed_refresh_keeps_last_reading_and_reports_stale(self):
        self.post_refresh()
        self.coordinator.minimum_interval = 0
        self.fail = True
        status, body = self.post_refresh()
        data = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "stale")
        self.assertEqual(data["power_w"], 30.0)
        self.assertIn("Wi-Fi unreachable", data["message"])


if __name__ == "__main__":
    unittest.main()
