"""Refresh coordination and unit conversion for the Hoymiles web app."""

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

MINIMUM_INVERTER_INTERVAL = 35.0


def _scaled(value, factor):
    if value is None:
        return None
    if isinstance(value, str) and value.lstrip("-").isdigit():
        value = int(value)
    return round(value * factor, 3)


def normalize_reading(raw):
    """Convert library JSON (camelCase) to units used by the UI."""
    grid_items = raw.get("sgsData") or raw.get("sgs_data") or []
    grid = grid_items[0] if grid_items else {}
    pv_items = raw.get("pvData") or raw.get("pv_data") or []
    pv = [{
        "port": item.get("portNumber", item.get("port_number")),
        "voltage_v": _scaled(item.get("voltage"), 0.1),
        "current_a": _scaled(item.get("current"), 0.01),
        "power_w": _scaled(item.get("power"), 0.1),
        "daily_energy_wh": item.get("energyDaily", item.get("energy_daily")),
        "total_energy_wh": item.get("energyTotal", item.get("energy_total")),
    } for item in pv_items]

    daily_wh = raw.get("dtuDailyEnergy", raw.get("dtu_daily_energy"))
    if isinstance(daily_wh, str) and daily_wh.lstrip("-").isdigit():
        daily_wh = int(daily_wh)
    if daily_wh is None:
        daily_wh = sum(item.get("energyDaily", item.get("energy_daily")) or 0 for item in pv_items)
    total_wh = sum(item.get("energyTotal", item.get("energy_total")) or 0 for item in pv_items) or None
    power = raw.get("dtuPower", raw.get("dtu_power"))
    if power is None and grid_items:
        power = grid.get("activePower", grid.get("active_power"))

    return {
        "device_serial_number": raw.get("deviceSerialNumber", raw.get("device_serial_number")),
        "power_w": _scaled(power, 0.1),
        "daily_energy_wh": daily_wh,
        "total_energy_wh": total_wh,
        "grid": {
            "voltage_v": _scaled(grid.get("voltage"), 0.1),
            "frequency_hz": _scaled(grid.get("frequency"), 0.01),
            "current_a": _scaled(grid.get("current"), 0.01),
            "power_factor": _scaled(grid.get("powerFactor", grid.get("power_factor")), 0.001),
            "temperature_c": _scaled(grid.get("temperature"), 0.1),
        },
        "pv": pv,
    }


class RefreshCoordinator:
    """Serialize reads, enforce 35 seconds between attempts, and retain data."""

    def __init__(self, read_function, minimum_interval=MINIMUM_INVERTER_INTERVAL,
                 clock=time.time, snapshot_path=None):
        self.read_function = read_function
        self.minimum_interval = minimum_interval
        self.clock = clock
        self.snapshot_path = Path(snapshot_path) if snapshot_path else None
        self._lock = threading.Lock()
        self._last_attempt = None
        self._last_success = None
        self._last_reading = None
        self._last_error = None
        self._load_snapshot()

    def _load_snapshot(self):
        if not self.snapshot_path or not self.snapshot_path.exists():
            return
        try:
            saved = json.loads(self.snapshot_path.read_text())
            reading = saved.get("reading")
            if not isinstance(reading, dict):
                return
            self._last_reading = reading
            self._last_success = saved.get("last_successful_update")
            self._last_attempt = saved.get("last_attempt")
        except (OSError, ValueError, TypeError):
            # A damaged cache must not prevent the web server from starting.
            return

    def _save_snapshot(self):
        if not self.snapshot_path:
            return
        self.snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.snapshot_path.with_suffix(".tmp")
        temporary.write_text(json.dumps({
            "reading": self._last_reading,
            "last_successful_update": self._last_success,
            "last_attempt": self._last_attempt,
        }))
        temporary.replace(self.snapshot_path)

    def snapshot(self):
        """Return cached data without contacting the inverter."""
        with self._lock:
            status = "stale" if self._last_error else ("ok" if self._last_reading else "unavailable")
            message = self._last_error or ("Cached data; no inverter request made." if self._last_reading else "No data cached yet. Press Refresh.")
            return self._response(status, message)

    def refresh(self):
        """Contact the inverter at most once per minimum interval."""
        with self._lock:
            now = self.clock()
            if self._last_attempt is not None and now - self._last_attempt < self.minimum_interval:
                remaining = self.minimum_interval - (now - self._last_attempt)
                if self._last_error:
                    return self._response("cached", f"{self._last_error}; try again in {remaining:.0f} seconds.")
                return self._response("cached", f"Refresh skipped; try again in {remaining:.0f} seconds.")

            self._last_attempt = now
            try:
                raw = self.read_function()
                if raw is None:
                    raise RuntimeError("Inverter returned no data")
                self._last_reading = normalize_reading(raw)
                self._last_success = now
                self._last_error = None
                self._save_snapshot()
                return self._response("ok", "Updated from inverter.")
            except Exception as exc:
                self._last_error = str(exc) or exc.__class__.__name__
                status = "stale" if self._last_reading is not None else "unavailable"
                return self._response(status, self._last_error)

    def _response(self, status, message):
        response = {
            "status": status,
            "message": message,
            "minimum_interval_seconds": self.minimum_interval,
            "reading": self._last_reading,
            "server_time": datetime.now(timezone.utc).isoformat(),
        }
        if self._last_reading is not None:
            response.update(self._last_reading)
        if self._last_success is not None:
            response["last_successful_update"] = self._last_success
        return response
