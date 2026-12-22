"""Calendar dropdown UI and validated hourly-range API filtering.

API schema under test (webapp only; store filtering is the backend's job):

    GET /api/production?view=hourly[&from=YYYY-MM-DD][&to=YYYY-MM-DD]

* ``from``/``to`` are Europe/Berlin calendar dates, inclusive.
* Either bound may be omitted; omitting both means all history.
* Malformed, duplicate, or reversed (from > to) bounds are 400 JSON and
  never reach the store or the inverter.
* Responses always carry ``from``/``to`` (``null`` when unrestricted) and
  ``history_bounds`` (``{"from": ..., "to": ...}`` or ``null``).
"""

import json
import threading
import unittest
from datetime import date, datetime, timedelta
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import urlopen
from zoneinfo import ZoneInfo

from refresh import RefreshCoordinator
from webapp import create_server

BERLIN = ZoneInfo("Europe/Berlin")


def berlin_epoch(year, month, day, hour=10):
    return datetime(year, month, day, hour, tzinfo=BERLIN).timestamp()


def berlin_date(epoch):
    return datetime.fromtimestamp(epoch, BERLIN).date().isoformat()


def june_points():
    """One 10:00 Berlin hour for each day 2026-06-09 .. 2026-06-13."""
    return [
        {"hour_start": berlin_epoch(2026, 6, day), "energy_wh": 600.0,
         "coverage_seconds": 3600, "sample_count": 20}
        for day in range(9, 14)
    ]


class FilteringFakeStore:
    """Fake that honours start_date/end_date kwargs like the real store."""

    def __init__(self, hourly_points=None):
        self.hourly_points = hourly_points if hourly_points is not None else []
        self.hourly_calls = []  # list of kwargs dicts, in call order

    def hourly_history(self, **kwargs):
        self.hourly_calls.append(dict(kwargs))
        start = kwargs.get("start_date")
        end = kwargs.get("end_date")
        low = (datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=BERLIN).timestamp()
               if start else None)
        high = (datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=BERLIN).timestamp()
                if end else None)
        # Use local-midnight bounds via date arithmetic, not +86400 across
        # DST: recompute the day-after-midnight properly.
        if end:
            next_day = datetime.strptime(end, "%Y-%m-%d").date() + timedelta(days=1)
            high = datetime(next_day.year, next_day.month, next_day.day,
                            tzinfo=BERLIN).timestamp()
        return [p for p in sorted(self.hourly_points, key=lambda p: p["hour_start"])
                if (low is None or p["hour_start"] >= low)
                and (high is None or p["hour_start"] < high)]

    def history_bounds(self, tz="Europe/Berlin"):
        if not self.hourly_points:
            return (None, None)
        dates = [berlin_date(p["hour_start"]) for p in self.hourly_points]
        return (min(dates), max(dates))


class NoBoundsFakeStore:
    """Store without history_bounds(); webapp must derive bounds instead."""

    def __init__(self, hourly_points=None):
        self.hourly_points = hourly_points if hourly_points is not None else []
        self.hourly_calls = []

    def hourly_history(self, **kwargs):
        self.hourly_calls.append(dict(kwargs))
        return list(self.hourly_points)


class CalendarApiTests(unittest.TestCase):
    def setUp(self):
        self.inverter_calls = []

        def read():
            self.inverter_calls.append(1)
            return {"device_serial_number": "X", "dtu_power": 1,
                    "dtu_daily_energy": 1, "sgs_data": [], "pv_data": []}

        self.coordinator = RefreshCoordinator(read, minimum_interval=35)
        self.store = FilteringFakeStore(june_points())
        self.server = create_server(self.coordinator, host="127.0.0.1", port=0,
                                    production_store=self.store)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = "http://127.0.0.1:%d" % self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def get(self, path):
        try:
            with urlopen(self.base_url + path, timeout=3) as response:
                return response.status, json.loads(response.read().decode())
        except HTTPError as exc:
            body = exc.read().decode()
            exc.close()
            return exc.code, json.loads(body)

    def test_unrestricted_hourly_is_backward_compatible(self):
        status, data = self.get("/api/production?view=hourly")
        self.assertEqual(status, 200)
        self.assertEqual(data["view"], "hourly")
        self.assertEqual(len(data["points"]), 5)
        self.assertIsNone(data["from"])
        self.assertIsNone(data["to"])
        self.assertEqual(data["history_bounds"],
                         {"from": "2026-06-09", "to": "2026-06-13"})
        # No kwargs at all: fake-store compatibility for stores that only
        # define hourly_history() with no date parameters.
        self.assertEqual(self.store.hourly_calls, [{}])

    def test_from_and_to_filter_inclusively_and_are_echoed(self):
        status, data = self.get(
            "/api/production?view=hourly&from=2026-06-10&to=2026-06-12")
        self.assertEqual(status, 200)
        self.assertEqual([berlin_date(p["hour_start"]) for p in data["points"]],
                         ["2026-06-10", "2026-06-11", "2026-06-12"])
        self.assertEqual(data["from"], "2026-06-10")
        self.assertEqual(data["to"], "2026-06-12")
        self.assertEqual(self.store.hourly_calls,
                         [{"start_date": "2026-06-10", "end_date": "2026-06-12",
                           "tz": "Europe/Berlin"}])
        self.assertEqual(self.inverter_calls, [])

    def test_single_day_range(self):
        status, data = self.get(
            "/api/production?view=hourly&from=2026-06-11&to=2026-06-11")
        self.assertEqual(status, 200)
        self.assertEqual(len(data["points"]), 1)
        self.assertEqual(berlin_date(data["points"][0]["hour_start"]), "2026-06-11")

    def test_from_only_passes_only_start_date(self):
        status, data = self.get("/api/production?view=hourly&from=2026-06-12")
        self.assertEqual(status, 200)
        self.assertEqual(data["from"], "2026-06-12")
        self.assertIsNone(data["to"])
        self.assertEqual([berlin_date(p["hour_start"]) for p in data["points"]],
                         ["2026-06-12", "2026-06-13"])
        self.assertEqual(self.store.hourly_calls,
                         [{"start_date": "2026-06-12", "tz": "Europe/Berlin"}])

    def test_to_only_passes_only_end_date(self):
        status, data = self.get("/api/production?view=hourly&to=2026-06-10")
        self.assertEqual(status, 200)
        self.assertIsNone(data["from"])
        self.assertEqual(data["to"], "2026-06-10")
        self.assertEqual([berlin_date(p["hour_start"]) for p in data["points"]],
                         ["2026-06-09", "2026-06-10"])
        self.assertEqual(self.store.hourly_calls,
                         [{"end_date": "2026-06-10", "tz": "Europe/Berlin"}])

    def test_range_with_no_rows_returns_empty_points_and_bounds(self):
        status, data = self.get(
            "/api/production?view=hourly&from=2026-07-01&to=2026-07-02")
        self.assertEqual(status, 200)
        self.assertEqual(data["points"], [])
        # Bounds describe available history, not the requested range.
        self.assertEqual(data["history_bounds"],
                         {"from": "2026-06-09", "to": "2026-06-13"})

    def test_malformed_bounds_are_400_without_store_or_inverter_contact(self):
        bad_values = ["2026-13-01", "2026-02-30", "2026-6-10", "10/06/2026",
                      "2026-06-10T00:00:00", "", "not-a-date", "20260610",
                      "2026/06/10", " 2026-06-10"]
        for bad in bad_values:
            for query in ("from=" + quote(bad, safe=""), "to=" + quote(bad, safe="")):
                with self.subTest(query=query):
                    self.store.hourly_calls.clear()
                    status, data = self.get(
                        "/api/production?view=hourly&" + query)
                    self.assertEqual(status, 400)
                    self.assertIn("error", data)
                    self.assertEqual(self.store.hourly_calls, [])
        self.assertEqual(self.inverter_calls, [])

    def test_malformed_bound_rejected_even_when_other_bound_valid(self):
        status, data = self.get(
            "/api/production?view=hourly&from=2026-06-10&to=bogus")
        self.assertEqual(status, 400)
        self.assertIn("error", data)
        self.assertEqual(self.store.hourly_calls, [])

    def test_duplicate_bounds_are_400(self):
        for query in ("from=2026-06-10&from=2026-06-11",
                      "to=2026-06-10&to=2026-06-11",
                      "from=2026-06-10&to=2026-06-12&to=2026-06-12"):
            with self.subTest(query=query):
                status, data = self.get("/api/production?view=hourly&" + query)
                self.assertEqual(status, 400)
                self.assertIn("error", data)
        self.assertEqual(self.store.hourly_calls, [])

    def test_reversed_range_is_400_without_store_or_inverter_contact(self):
        status, data = self.get(
            "/api/production?view=hourly&from=2026-06-12&to=2026-06-10")
        self.assertEqual(status, 400)
        self.assertIn("error", data)
        self.assertEqual(self.store.hourly_calls, [])
        self.assertEqual(self.inverter_calls, [])

    def test_empty_history_bounds_become_null(self):
        server = create_server(self.coordinator, host="127.0.0.1", port=0,
                               production_store=FilteringFakeStore([]))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen("http://127.0.0.1:%d/api/production?view=hourly"
                         % server.server_port, timeout=3) as response:
                data = json.loads(response.read().decode())
            self.assertEqual(data["points"], [])
            self.assertIsNone(data["history_bounds"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_bounds_derived_when_store_has_no_history_bounds(self):
        server = create_server(
            self.coordinator, host="127.0.0.1", port=0,
            production_store=NoBoundsFakeStore(june_points()))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen("http://127.0.0.1:%d/api/production?view=hourly"
                         % server.server_port, timeout=3) as response:
                data = json.loads(response.read().decode())
            self.assertEqual(data["history_bounds"],
                             {"from": "2026-06-09", "to": "2026-06-13"})
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)

    def test_day_view_unchanged_by_hourly_range_params(self):
        # Day view keeps its existing date handling and never calls hourly.
        status, data = self.get(
            "/api/production?view=day&date=2026-06-11&from=2026-06-10")
        # No day_series on the fake -> 500 from the handler's guarded call,
        # which is pre-existing behaviour; the key point is no hourly call.
        self.assertNotEqual(status, 200)
        self.assertEqual(self.store.hourly_calls, [])


class CalendarPageTests(unittest.TestCase):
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

    def page(self):
        with urlopen(self.base_url + "/", timeout=3) as response:
            return response.read().decode()

    def test_dropdown_has_all_presets_in_order(self):
        body = self.page()
        self.assertIn('<label for="history-range">', body)
        self.assertIn('<select id="history-range"', body)
        expected = [
            '<option value="all" selected>All history</option>',
            '<option value="today">Today</option>',
            '<option value="last7">Last 7 days</option>',
            '<option value="last30">Last 30 days</option>',
            '<option value="custom">Custom range</option>',
        ]
        position = -1
        for option in expected:
            found = body.find(option)
            self.assertNotEqual(found, -1, option)
            self.assertGreater(found, position, "options out of order")
            position = found

    def test_custom_calendars_and_apply_are_present_but_hidden(self):
        body = self.page()
        self.assertIn('<div id="custom-range"', body)
        self.assertIn('id="custom-range" class="custom-range" hidden', body)
        self.assertIn('<label for="history-from">From</label>', body)
        self.assertIn('<input type="date" id="history-from"', body)
        self.assertIn('<label for="history-to">To</label>', body)
        self.assertIn('<input type="date" id="history-to"', body)
        self.assertIn('<button type="button" id="history-apply">Apply</button>', body)
        # History controls belong to the hourly view, hidden while day shows.
        self.assertIn('id="history-controls" class="history-controls" hidden', body)

    def test_accessible_error_element(self):
        body = self.page()
        self.assertIn('id="history-range-error"', body)
        self.assertIn('role="alert"', body)
        self.assertIn('aria-live="assertive"', body)
        # Date inputs point at the error for screen readers.
        self.assertIn('id="history-from" name="from" aria-describedby="history-range-error"', body)
        self.assertIn('id="history-to" name="to" aria-describedby="history-range-error"', body)

    def test_preset_url_generation_uses_api_from_to_in_berlin(self):
        body = self.page()
        # Presets map to inclusive Berlin-date spans ending today:
        # today -> 0 days back, last7 -> 6, last30 -> 29.
        self.assertIn("today: 0", body)
        self.assertIn("last7: 6", body)
        self.assertIn("last30: 29", body)
        self.assertIn("Europe/Berlin", body)
        self.assertIn("'/api/production?view=hourly&from='", body)
        self.assertIn("+ '&to=' +", body)
        self.assertIn("function hourlyRangeParams", body)
        self.assertIn("function berlinToday", body)
        # 'all' must stay unrestricted for backward compatibility.
        self.assertIn("if (rangeValue === 'all')", body)

    def test_preset_selection_loads_via_api_not_client_side_hiding(self):
        body = self.page()
        self.assertIn("historyRangeSelect.addEventListener('change'", body)
        self.assertIn("customRange.hidden = rangeValue !== 'custom'", body)
        # Preset (non-custom) change fetches; custom only reveals calendars.
        self.assertIn("if (rangeValue !== 'custom') loadPlot();", body)

    def test_custom_apply_validates_and_preserves_plot_on_error(self):
        body = self.page()
        self.assertIn("historyApply.addEventListener('click'", body)
        self.assertIn("function applyCustomRange", body)
        self.assertIn("From date must be on or before the To date", body)
        self.assertIn("Both From and To dates are required", body)
        # Invalid apply shows the alert and returns before any fetch.
        self.assertIn("showHistoryError(", body)
        self.assertIn("aria-invalid", body)
        # Valid apply clears the error and loads the filtered plot.
        self.assertIn("clearHistoryError();", body)

    def test_load_plot_uses_selected_range_for_hourly_only(self):
        body = self.page()
        self.assertIn("hourlyUrlForRange", body)
        self.assertIn("productionView === 'hourly'", body)

    def test_no_external_resources_introduced(self):
        body = self.page()
        self.assertNotIn("http://", body)
        self.assertNotIn("https://", body)
        self.assertNotIn("<script src", body)
        self.assertNotIn("<link", body)


if __name__ == "__main__":
    unittest.main()
