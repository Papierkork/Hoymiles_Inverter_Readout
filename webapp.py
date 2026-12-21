"""On-demand Hoymiles web interface for the local DTUBI network.

Run with the project virtual environment:
    .venv/bin/python webapp.py 10.10.100.254 --local-addr 10.10.100.150

The server does not poll automatically. POST /api/refresh is the only endpoint
that contacts the inverter. A lock and a 35-second throttle enforce the
hoymiles-wifi recommendation; cached data is retained on failures.
"""

import argparse
import asyncio
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from refresh import MINIMUM_INVERTER_INTERVAL, RefreshCoordinator

try:
    from hoymiles_wifi.dtu import DTU
    from hoymiles_wifi.hoymiles import is_encrypted_dtu
    from google.protobuf.json_format import MessageToDict
except ImportError:
    print("Missing dependency: run .venv/bin/pip install hoymiles-wifi", file=sys.stderr)
    raise


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Hoymiles inverter</title>
<style>
:root { color-scheme: light dark; font-family: system-ui, sans-serif; }
body { margin: 0; padding: 20px; max-width: 960px; background: #f4f6f8; color: #17202a; }
header { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between; }
h1 { font-size: 1.5rem; margin: 0; }
button { border: 0; border-radius: 8px; padding: 12px 18px; font-size: 1rem; cursor: pointer; background: #1769aa; color: white; }
button:disabled { opacity: .6; cursor: wait; }
#status { margin: 16px 0; padding: 12px; border-radius: 8px; background: #fff; }
#status.ok { border-left: 5px solid #18864b; }
#status.stale, #status.unavailable { border-left: 5px solid #b26a00; background: #fff4df; }
#status.cached { border-left: 5px solid #6b7280; }
.cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; }
.card, section { background: white; border-radius: 8px; padding: 16px; }
.card .value { display: block; font-size: 1.8rem; font-weight: 700; margin-top: 6px; }
.card .label { color: #52606d; }
section { margin-top: 16px; }
table { width: 100%; border-collapse: collapse; }
th, td { text-align: left; padding: 8px 4px; border-bottom: 1px solid #e5e7eb; }
.muted { color: #52606d; }
@media (prefers-color-scheme: dark) {
  body { background: #111827; color: #f3f4f6; }
  #status, .card, section { background: #1f2937; }
  .muted, .card .label { color: #d1d5db; }
  th, td { border-color: #4b5563; }
}
</style>
</head>
<body>
<header><h1>Hoymiles inverter</h1><button id="refresh" type="button">Refresh inverter data</button></header>
<p class="muted">Data is read only when you press Refresh. Minimum interval: 35 seconds.</p>
<div id="status" role="status">Loading cached data…</div>
<div class="cards">
  <div class="card"><span class="label">Recent power</span><span class="value" id="power">—</span></div>
  <div class="card"><span class="label">Daily energy</span><span class="value" id="daily">—</span></div>
  <div class="card"><span class="label">Total energy</span><span class="value" id="total">—</span></div>
</div>
<section><h2>Recent grid parameters</h2><table><tbody>
<tr><th>Voltage</th><td id="voltage">—</td></tr>
<tr><th>Frequency</th><td id="frequency">—</td></tr>
<tr><th>Current</th><td id="current">—</td></tr>
<tr><th>Power factor</th><td id="power-factor">—</td></tr>
<tr><th>Temperature</th><td id="temperature">—</td></tr>
</tbody></table></section>
<section><h2>PV strings</h2><div id="pv">No string data cached.</div></section>
<p class="muted" id="updated"></p>
<script>
const statusBox = document.getElementById('status');
const button = document.getElementById('refresh');
function text(id, value, unit) { document.getElementById(id).textContent = value == null ? '—' : value + ' ' + unit; }
function show(data) {
  statusBox.className = data.status || 'unavailable';
  statusBox.textContent = data.message || 'No data available.';
  text('power', data.power_w, 'W');
  text('daily', data.daily_energy_wh == null ? null : (data.daily_energy_wh / 1000).toFixed(3), 'kWh');
  text('total', data.total_energy_wh == null ? null : (data.total_energy_wh / 1000).toFixed(3), 'kWh');
  const grid = data.grid || {};
  text('voltage', grid.voltage_v, 'V');
  text('frequency', grid.frequency_hz, 'Hz');
  text('current', grid.current_a, 'A');
  text('power-factor', grid.power_factor, '');
  text('temperature', grid.temperature_c, '°C');
  const pv = document.getElementById('pv');
  pv.textContent = '';
  (data.pv || []).forEach(item => {
    const row = document.createElement('div');
    row.textContent = 'String ' + item.port + ': ' + item.power_w + ' W, ' + item.voltage_v + ' V, ' + item.current_a + ' A';
    pv.appendChild(row);
  });
  if (!data.pv || !data.pv.length) pv.textContent = 'No string data cached.';
  document.getElementById('updated').textContent = data.last_successful_update ? 'Last successful inverter update: ' + new Date(data.last_successful_update * 1000).toLocaleString() : 'No successful inverter update yet.';
}
async function load() {
  try {
    const response = await fetch('/api/data', {cache: 'no-store'});
    show(await response.json());
  } catch (error) { statusBox.textContent = 'Web interface unavailable: ' + error; }
}
button.addEventListener('click', async () => {
  button.disabled = true;
  statusBox.textContent = 'Requesting inverter data…';
  try {
    const response = await fetch('/api/refresh', {method: 'POST', cache: 'no-store'});
    show(await response.json());
  } catch (error) { statusBox.textContent = 'Refresh failed: ' + error; }
  finally { button.disabled = false; }
});
load();
</script>
</body>
</html>
"""


class HoymilesReader:
    """Read one complete real-data response on demand."""

    def __init__(self, host, local_addr=None, timeout=12):
        self.host = host
        self.local_addr = local_addr
        self.timeout = timeout

    def read(self):
        return asyncio.run(self._read_async())

    async def _read_async(self):
        dtu = DTU(self.host, local_addr=self.local_addr, timeout=self.timeout)
        info = await dtu.async_app_information_data()
        if info is None:
            raise RuntimeError(f"Inverter {self.host}:10081 is unreachable or not responding")
        dtu.dtu_time_offset = info.timestamp - round(time.time())
        dtu.is_encrypted = bool(is_encrypted_dtu(info.dtu_info.dfs))
        dtu.enc_rand = info.dtu_info.enc_rand
        raw = await dtu.async_get_real_data_new()
        if raw is None:
            raise RuntimeError("Inverter returned no real-data response")
        return MessageToDict(raw)


class HoymilesHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, coordinator):
        self.coordinator = coordinator
        super().__init__(address, HoymilesHandler)


class HoymilesHandler(BaseHTTPRequestHandler):
    server_version = "HoymilesLocal/1.0"

    def log_message(self, format, *args):
        print("%s - %s" % (self.address_string(), format % args), file=sys.stderr)

    def do_GET(self):
        if self.path == "/":
            self._send_bytes(200, "text/html; charset=utf-8", PAGE.encode())
        elif self.path in ("/api/data", "/api/refresh"):
            self._send_json(self.server.coordinator.snapshot())
        else:
            self._send_json({"error": "Not found"}, 404)

    def do_HEAD(self):
        if self.path == "/":
            self._send_bytes(200, "text/html; charset=utf-8", b"")
        else:
            self._send_json({"error": "Not found"}, 404)

    def do_POST(self):
        if self.path == "/api/refresh":
            self._send_json(self.server.coordinator.refresh())
        else:
            self._send_json({"error": "Not found"}, 404)

    def _send_json(self, payload, status=200):
        body = json.dumps(payload).encode()
        self._send_bytes(status, "application/json; charset=utf-8", body)

    def _send_bytes(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def create_server(coordinator, host="0.0.0.0", port=8080):
    return HoymilesHTTPServer((host, port), coordinator)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", help="Inverter/DTUBI IP address")
    parser.add_argument("--local-addr", help="Pi address on the DTUBI subnet")
    parser.add_argument("--listen", default="0.0.0.0", help="Web interface listen address")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--snapshot", default=str(Path(__file__).parent / "data" / "last-reading.json"))
    args = parser.parse_args()

    reader = HoymilesReader(args.host, args.local_addr)
    coordinator = RefreshCoordinator(
        reader.read,
        minimum_interval=MINIMUM_INVERTER_INTERVAL,
        snapshot_path=args.snapshot,
    )
    server = create_server(coordinator, args.listen, args.port)
    print(f"Hoymiles web interface: http://{args.listen}:{args.port}/", flush=True)
    print("Inverter polls only on POST /api/refresh; minimum interval is 35 seconds.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
