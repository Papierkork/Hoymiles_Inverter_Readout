"""Hoymiles web interface with three-minute SQLite production history.

Run with the project virtual environment:
    .venv/bin/python webapp.py 10.10.100.254 --local-addr 10.10.100.150

The web server samples the inverter every three minutes in the background.
POST /api/refresh also reads on demand. Both paths share one lock and a
35-second throttle; GET/HEAD requests never contact the inverter. Successful
readings are stored in SQLite and cached data is retained on failures.
"""

import argparse
import asyncio
import json
import re
import sys
import time
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from refresh import MINIMUM_INVERTER_INTERVAL, RefreshCoordinator
from production import DEFAULT_DATABASE, ProductionStore
from sampler import ProductionSampler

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
#production-plot svg { display: block; width: 100%; height: auto; }
#production-plot text { font-family: system-ui, sans-serif; font-size: 12px; fill: currentColor; }
.production-controls { display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0; }
.production-controls button[aria-pressed="true"] { background: #0d4f80; outline: 2px solid currentColor; }
.history-controls, .custom-range { display: flex; flex-wrap: wrap; gap: 8px; align-items: end; margin: 12px 0; }
.history-controls label, .custom-range label { display: block; margin-bottom: 4px; }
.history-controls select, .custom-range input { font: inherit; padding: 8px; border: 1px solid #9aa5b1; border-radius: 8px; background: white; color: #17202a; min-width: 140px; }
.custom-range input { min-width: 150px; }
#history-range-error { flex-basis: 100%; margin: 0; padding: 8px 12px; border-radius: 8px; background: #fff4df; border-left: 5px solid #b26a00; }
@media (max-width: 560px) {
  .history-controls select, .custom-range input { width: 100%; min-width: 0; }
  .custom-range button { width: 100%; }
}
@media (prefers-color-scheme: dark) {
  body { background: #111827; color: #f3f4f6; }
  #status, .card, section { background: #1f2937; }
  .muted, .card .label { color: #d1d5db; }
  th, td { border-color: #4b5563; }
  .history-controls select, .custom-range input { background: #1f2937; color: #f3f4f6; border-color: #4b5563; }
  #history-range-error { background: #4a3505; }
}
</style>
</head>
<body>
<header><h1>Hoymiles inverter</h1><button id="refresh" type="button">Refresh inverter data</button></header>
<p class="muted">Automatic samples every 3 minutes; Refresh reads on demand. Minimum inverter request interval: 35 seconds.</p>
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
<section aria-labelledby="production-heading">
  <h2 id="production-heading">Production</h2>
  <div class="production-controls" role="group" aria-label="Production view">
    <button type="button" data-production-view="day" aria-pressed="true">Today (3 min)</button>
    <button type="button" data-production-view="hourly" aria-pressed="false">Hourly history</button>
  </div>
  <div id="history-controls" class="history-controls" hidden>
    <div>
      <label for="history-range">History range</label>
      <select id="history-range" name="history-range">
        <option value="all" selected>All history</option>
        <option value="today">Today</option>
        <option value="last7">Last 7 days</option>
        <option value="last30">Last 30 days</option>
        <option value="custom">Custom range</option>
      </select>
    </div>
    <p id="history-range-error" role="alert" aria-live="assertive" hidden></p>
    <div id="custom-range" class="custom-range" hidden>
      <div>
        <label for="history-from">From</label>
        <input type="date" id="history-from" name="from" aria-describedby="history-range-error">
      </div>
      <div>
        <label for="history-to">To</label>
        <input type="date" id="history-to" name="to" aria-describedby="history-range-error">
      </div>
      <button type="button" id="history-apply">Apply</button>
    </div>
  </div>
  <div id="production-plot"></div>
  <p id="production-summary" aria-live="polite">Loading production data…</p>
  <p id="production-empty" hidden>No production data recorded yet.</p>
  <p class="muted" id="production-note"></p>
</section>
<p class="muted" id="updated"></p>
<script>
const statusBox = document.getElementById('status');
const button = document.getElementById('refresh');
function text(id, value, unit) { document.getElementById(id).textContent = value == null ? '—' : value + ' ' + unit; }
function show(data) {
  statusBox.className = data.status || 'unavailable';
  statusBox.textContent = data.message || 'No data available.';
  const unreachable = typeof data.message === 'string' && data.message.includes('inverter unreachable');
  const blank = (value) => unreachable ? null : value;
  text('power', blank(data.power_w), 'W');
  text('daily', data.daily_energy_wh == null ? null : (data.daily_energy_wh / 1000).toFixed(3), 'kWh');
  text('total', data.total_energy_wh == null ? null : (data.total_energy_wh / 1000).toFixed(3), 'kWh');
  const grid = data.grid || {};
  text('voltage', blank(grid.voltage_v), 'V');
  text('frequency', blank(grid.frequency_hz), 'Hz');
  text('current', blank(grid.current_a), 'A');
  text('power-factor', blank(grid.power_factor), '');
  text('temperature', blank(grid.temperature_c), '°C');
  const pv = document.getElementById('pv');
  pv.textContent = '';
  if (unreachable) {
    pv.textContent = '—';
  } else {
    (data.pv || []).forEach(item => {
      const row = document.createElement('div');
      row.textContent = 'String ' + item.port + ': ' + item.power_w + ' W, ' + item.voltage_v + ' V, ' + item.current_a + ' A';
      pv.appendChild(row);
    });
    if (!data.pv || !data.pv.length) pv.textContent = 'No string data cached.';
  }
  document.getElementById('updated').textContent = data.last_successful_update ? 'Last successful inverter update: ' + new Date(data.last_successful_update * 1000).toLocaleString() : 'No successful inverter update yet.';
}
let productionView = 'day';
let plotRendered = false;
const plotBox = document.getElementById('production-plot');
const summaryEl = document.getElementById('production-summary');
const emptyEl = document.getElementById('production-empty');
const noteEl = document.getElementById('production-note');
const historyControls = document.getElementById('history-controls');
const historyRangeSelect = document.getElementById('history-range');
const customRange = document.getElementById('custom-range');
const historyFromInput = document.getElementById('history-from');
const historyToInput = document.getElementById('history-to');
const historyApply = document.getElementById('history-apply');
const historyErrorEl = document.getElementById('history-range-error');
// Days back from today (Europe/Berlin) for inclusive preset spans ending today.
const HISTORY_PRESET_DAYS_BACK = {today: 0, last7: 6, last30: 29};
function berlinToday() {
  const parts = new Intl.DateTimeFormat('en-GB', {timeZone: 'Europe/Berlin', year: 'numeric', month: '2-digit', day: '2-digit'}).formatToParts(new Date());
  const v = {}; parts.forEach(p => { v[p.type] = p.value; });
  return v.year + '-' + v.month + '-' + v.day;
}
function shiftDateStr(dateStr, days) {
  const [y, m, d] = dateStr.split('-').map(Number);
  return new Date(Date.UTC(y, m - 1, d + days)).toISOString().slice(0, 10);
}
function hourlyRangeParams(rangeValue, fromValue, toValue) {
  if (rangeValue === 'all') return null;
  if (rangeValue === 'custom') return {from: fromValue, to: toValue};
  const daysBack = HISTORY_PRESET_DAYS_BACK[rangeValue];
  if (daysBack == null) return null;
  const today = berlinToday();
  return {from: shiftDateStr(today, -daysBack), to: today};
}
function hourlyUrlForRange(rangeValue, fromValue, toValue) {
  const params = hourlyRangeParams(rangeValue, fromValue, toValue);
  if (!params || !params.from || !params.to) return '/api/production?view=hourly';
  return '/api/production?view=hourly&from=' + encodeURIComponent(params.from) + '&to=' + encodeURIComponent(params.to);
}
function showHistoryError(message) {
  historyErrorEl.textContent = message;
  historyErrorEl.hidden = false;
}
function clearHistoryError() {
  historyErrorEl.textContent = '';
  historyErrorEl.hidden = true;
  historyFromInput.removeAttribute('aria-invalid');
  historyToInput.removeAttribute('aria-invalid');
}
function isValidDateStr(value) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const parsed = new Date(value + 'T00:00:00Z');
  return !Number.isNaN(parsed.getTime()) && parsed.toISOString().slice(0, 10) === value;
}
function applyCustomRange() {
  const from = historyFromInput.value.trim();
  const to = historyToInput.value.trim();
  if (!from || !to) {
    if (!from) historyFromInput.setAttribute('aria-invalid', 'true');
    if (!to) historyToInput.setAttribute('aria-invalid', 'true');
    showHistoryError('Both From and To dates are required.');
    return;
  }
  if (!isValidDateStr(from) || !isValidDateStr(to)) {
    historyFromInput.setAttribute('aria-invalid', 'true');
    historyToInput.setAttribute('aria-invalid', 'true');
    showHistoryError('From and To dates must be valid YYYY-MM-DD dates.');
    return;
  }
  if (from > to) {
    historyFromInput.setAttribute('aria-invalid', 'true');
    historyToInput.setAttribute('aria-invalid', 'true');
    showHistoryError('From date must be on or before the To date.');
    return;
  }
  clearHistoryError();
  loadPlot();
}
function berlinParts(epoch, options) {
  return new Intl.DateTimeFormat('en-GB', Object.assign({timeZone: 'Europe/Berlin', hour12: false}, options)).format(new Date(epoch * 1000));
}
function berlinTime(epoch) { return berlinParts(epoch, {hour: '2-digit', minute: '2-digit'}); }
function berlinDateTime(epoch) { return berlinParts(epoch, {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'}); }
function berlinOffsetMinutes(epochMs) {
  const parts = new Intl.DateTimeFormat('en-GB', {timeZone: 'Europe/Berlin', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false}).formatToParts(new Date(epochMs));
  const v = {}; parts.forEach(p => { v[p.type] = p.value; });
  return Math.round((Date.UTC(+v.year, +v.month - 1, +v.day, +v.hour % 24, +v.minute, +v.second) - epochMs) / 60000);
}
function berlinMidnightEpoch(dateStr) {
  const [y, m, d] = dateStr.split('-').map(Number);
  let ms = Date.UTC(y, m - 1, d);
  ms -= berlinOffsetMinutes(ms) * 60000;
  return ms / 1000;
}
function berlinDayBounds(dateStr) {
  const [y, m, d] = dateStr.split('-').map(Number);
  const start = berlinMidnightEpoch(dateStr);
  const next = new Date(Date.UTC(y, m - 1, d + 1));
  const nextStr = next.toISOString().slice(0, 10);
  return {start: start, end: berlinMidnightEpoch(nextStr)};
}
function showEmpty() {
  plotBox.innerHTML = '';
  emptyEl.hidden = false;
  emptyEl.textContent = 'No production data recorded yet.';
  summaryEl.textContent = 'No production data recorded yet.';
  noteEl.textContent = '';
  plotRendered = false;
}
function axes(svg, plot, yMax, yTicks, yUnit, xTicks) {
  yTicks.forEach(t => {
    const y = plot.top + plot.height * (1 - t / yMax);
    svg += '<line x1="' + plot.left + '" y1="' + y + '" x2="' + (plot.left + plot.width) + '" y2="' + y + '" stroke="currentColor" opacity="0.2"/>';
    svg += '<text x="' + (plot.left - 6) + '" y="' + (y + 4) + '" text-anchor="end">' + t + yUnit + '</text>';
  });
  xTicks.forEach(t => {
    svg += '<line x1="' + t.x + '" y1="' + plot.top + '" x2="' + t.x + '" y2="' + (plot.top + plot.height) + '" stroke="currentColor" opacity="0.15"/>';
    svg += '<text x="' + t.x + '" y="' + (plot.top + plot.height + 18) + '" text-anchor="middle">' + t.label + '</text>';
  });
  return svg;
}
function renderDay(data) {
  const points = (data.points || []).slice().sort((a, b) => a.timestamp - b.timestamp);
  const valid = points.filter(p => typeof p.power_w === 'number');
  if (!valid.length) { showEmpty(); return; }
  const plot = {left: 56, top: 16, width: 648, height: 240};
  const bounds = berlinDayBounds(data.date);
  const start = bounds.start;
  const end = bounds.end;
  const interval = data.interval_seconds || 180;
  const max = Math.max.apply(null, valid.map(p => p.power_w));
  const yMax = Math.ceil(max / 50) * 50 || 50;
  const yTicks = [0, yMax / 4, yMax / 2, 3 * yMax / 4, yMax].map(v => Math.round(v * 100) / 100);
  const x = ts => plot.left + plot.width * (ts - start) / (end - start);
  const y = v => plot.top + plot.height * (1 - v / yMax);
  const xTicks = []; for (let i = 0; i <= 8; i++) { const ts = start + (end - start) * i / 8; xTicks.push({x: x(ts), label: berlinTime(ts)}); }
  let svg = '<svg viewBox="0 0 720 300" role="img" aria-label="Production power in watts for ' + data.date + '" width="100%">';
  svg = axes(svg, plot, yMax, yTicks, ' W', xTicks);
  // Split into segments at null readings or gaps over 1.5 intervals: gaps stay gaps.
  const segments = []; let current = [];
  points.forEach((p, idx) => {
    const broken = typeof p.power_w !== 'number' || (idx && typeof points[idx - 1].power_w === 'number' && p.timestamp - points[idx - 1].timestamp > interval * 1.5);
    if (broken && current.length) { segments.push(current); current = []; }
    if (typeof p.power_w === 'number') current.push(p);
  });
  if (current.length) segments.push(current);
  segments.forEach(seg => {
    if (seg.length === 1) { svg += '<circle cx="' + x(seg[0].timestamp) + '" cy="' + y(seg[0].power_w) + '" r="3" fill="#1769aa"/>'; return; }
    svg += '<polyline fill="none" stroke="#1769aa" stroke-width="2" points="' + seg.map(p => x(p.timestamp).toFixed(1) + ',' + y(p.power_w).toFixed(1)).join(' ') + '"/>';
  });
  svg += '<text x="' + (plot.left + plot.width / 2) + '" y="292" text-anchor="middle">Time (Europe/Berlin)</text>';
  svg += '<text x="14" y="' + (plot.top + plot.height / 2) + '" text-anchor="middle" transform="rotate(-90 14 ' + (plot.top + plot.height / 2) + ')">Power (W)</text>';
  svg += '</svg>';
  plotBox.innerHTML = svg; emptyEl.hidden = true; plotRendered = true;
  const peak = valid.reduce((a, b) => b.power_w > a.power_w ? b : a);
  const avg = valid.reduce((s, p) => s + p.power_w, 0) / valid.length;
  summaryEl.textContent = 'Production on ' + data.date + ' (' + (data.timezone || 'Europe/Berlin') + '): ' + valid.length + ' samples, peak ' + peak.power_w + ' W at ' + berlinTime(peak.timestamp) + ', average ' + avg.toFixed(1) + ' W. Gaps are shown as breaks, not zero-filled.';
  noteEl.textContent = 'Today (3 min): Europe/Berlin local day, 00:00-24:00, resetting at local midnight. Samples every ' + interval + ' seconds.';
}
function renderHourly(data) {
  const points = (data.points || []).slice().sort((a, b) => a.hour_start - b.hour_start);
  if (!points.length) { showEmpty(); return; }
  const plot = {left: 56, top: 16, width: 648, height: 240};
  const max = Math.max.apply(null, points.map(p => p.energy_wh || 0).concat([0]));
  const useKwh = max >= 1000;
  const divisor = useKwh ? 1000 : 1;
  const unit = useKwh ? 'kWh' : 'Wh';
  const yMax = Math.ceil((max / divisor) / 10) * 10 || 10;
  const yTicks = [0, yMax / 4, yMax / 2, 3 * yMax / 4, yMax].map(v => Math.round(v * 100) / 100);
  const slot = plot.width / points.length;
  const barW = Math.max(1, slot * 0.6);
  const step = Math.max(1, Math.ceil(points.length / 8));
  const xTicks = []; points.forEach((p, i) => { if (i % step === 0 || i === points.length - 1) xTicks.push({x: plot.left + slot * i + slot / 2, label: berlinDateTime(p.hour_start)}); });
  let svg = '<svg viewBox="0 0 720 300" role="img" aria-label="Hourly production energy in ' + unit + '" width="100%">';
  svg = axes(svg, plot, yMax, yTicks, ' ' + unit, xTicks);
  points.forEach((p, i) => {
    const h = plot.height * ((p.energy_wh || 0) / divisor / yMax);
    svg += '<rect x="' + (plot.left + slot * i + (slot - barW) / 2).toFixed(1) + '" y="' + (plot.top + plot.height - h).toFixed(1) + '" width="' + barW.toFixed(1) + '" height="' + h.toFixed(1) + '" fill="#1769aa"><title>' + berlinDateTime(p.hour_start) + ': ' + p.energy_wh + ' Wh, coverage ' + p.coverage_seconds + 's, ' + p.sample_count + ' samples</title></rect>';
  });
  svg += '<text x="' + (plot.left + plot.width / 2) + '" y="292" text-anchor="middle">Hour (Europe/Berlin)</text>';
  svg += '<text x="14" y="' + (plot.top + plot.height / 2) + '" text-anchor="middle" transform="rotate(-90 14 ' + (plot.top + plot.height / 2) + ')">Energy (' + unit + ')</text>';
  svg += '</svg>';
  plotBox.innerHTML = svg; emptyEl.hidden = true; plotRendered = true;
  const total = points.reduce((s, p) => s + (p.energy_wh || 0), 0);
  const last = points[points.length - 1];
  const rangeLabel = data.from && data.to ? ' (' + data.from + ' to ' + data.to + ')' : data.from ? ' (from ' + data.from + ')' : data.to ? ' (through ' + data.to + ')' : '';
  summaryEl.textContent = 'Hourly history' + rangeLabel + ': ' + points.length + ' hours, total ' + (total / divisor).toFixed(2) + ' ' + unit + '. Latest hour ' + berlinDateTime(last.hour_start) + ': ' + last.energy_wh + ' Wh (coverage ' + last.coverage_seconds + ' seconds, ' + last.sample_count + ' samples). Values are approximate.';
  const boundsLabel = data.history_bounds ? 'Available history: ' + data.history_bounds.from + ' to ' + data.history_bounds.to + ' (Europe/Berlin). ' : '';
  noteEl.textContent = boundsLabel + 'Hourly history: indefinite hourly Wh rollups, approximate. Energy is estimated from sampled readings; each bar carries coverage_seconds and sample_count.';
}
function renderPlot(data) {
  if (data.view === 'hourly') renderHourly(data); else renderDay(data);
}
async function loadPlot() {
  try {
    const url = productionView === 'hourly' ? hourlyUrlForRange(historyRangeSelect.value, historyFromInput.value, historyToInput.value) : '/api/production?view=day';
    const response = await fetch(url, {cache: 'no-store'});
    if (!response.ok) throw new Error('HTTP ' + response.status);
    renderPlot(await response.json());
  } catch (error) {
    if (!plotRendered) showEmpty();
  }
}
document.querySelectorAll('[data-production-view]').forEach(btn => {
  btn.addEventListener('click', () => {
    productionView = btn.dataset.productionView;
    document.querySelectorAll('[data-production-view]').forEach(b => b.setAttribute('aria-pressed', String(b === btn)));
    historyControls.hidden = productionView !== 'hourly';
    loadPlot();
  });
});
historyRangeSelect.addEventListener('change', () => {
  const rangeValue = historyRangeSelect.value;
  customRange.hidden = rangeValue !== 'custom';
  if (rangeValue !== 'custom') loadPlot();
});
historyApply.addEventListener('click', applyCustomRange);
async function load() {
  try {
    const response = await fetch('/api/data', {cache: 'no-store'});
    show(await response.json());
  } catch (error) { statusBox.textContent = 'Web interface unavailable: ' + error; }
  loadPlot();
}
button.addEventListener('click', async () => {
  button.disabled = true;
  statusBox.textContent = 'Requesting inverter data…';
  try {
    const response = await fetch('/api/refresh', {method: 'POST', cache: 'no-store'});
    const data = await response.json();
    show(data);
    if (data.status === 'ok') loadPlot();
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
            raise RuntimeError("inverter unreachable")
        dtu.dtu_time_offset = info.timestamp - round(time.time())
        dtu.is_encrypted = bool(is_encrypted_dtu(info.dtu_info.dfs))
        dtu.enc_rand = info.dtu_info.enc_rand
        raw = await dtu.async_get_real_data_new()
        if raw is None:
            raise RuntimeError("Inverter returned no real-data response")
        return MessageToDict(raw)


BERLIN_TZ = ZoneInfo("Europe/Berlin")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _parse_day_date(value):
    """Return a date for strict YYYY-MM-DD, or None if invalid."""
    if not isinstance(value, str) or not _DATE_RE.match(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _epoch_from(item, keys):
    """Numeric epoch from the first numeric key, else parse an ISO string key."""
    for key in keys:
        value = item.get(key)
        if _is_number(value):
            return value
    for key in keys:
        value = item.get(key)
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
    return None


def _normalize_day_points(raw):
    """Accept dict/tuple/list shapes from a store; preserve null powers (gaps).

    The real ProductionStore puts epochs in timestamp_utc/bucket_start_utc
    and ISO local strings in timestamp, so numeric *_utc keys take priority.
    """
    if isinstance(raw, dict):
        raw = raw.get("points") or raw.get("series") or raw.get("data") or []
    if not isinstance(raw, (list, tuple)):
        return []
    points = []
    for item in raw:
        if isinstance(item, dict):
            timestamp = _epoch_from(item, ("timestamp_utc", "bucket_start_utc",
                                           "epoch", "ts", "timestamp",
                                           "local_timestamp", "bucket_start"))
            power = item.get("power_w", item.get("power"))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            timestamp, power = item[0], item[1]
        else:
            continue
        if not _is_number(timestamp):
            continue
        points.append({"timestamp": timestamp, "power_w": power if _is_number(power) or power is None else None})
    points.sort(key=lambda p: p["timestamp"])
    return points


def _normalize_hourly_points(raw):
    if isinstance(raw, dict):
        raw = raw.get("points") or raw.get("data") or []
    if not isinstance(raw, (list, tuple)):
        return []
    points = []
    for item in raw:
        if isinstance(item, dict):
            hour_start = _epoch_from(item, ("hour_start_utc", "hour_start",
                                            "hour_start_iso", "timestamp", "epoch", "start"))
            energy = item.get("energy_wh", item.get("energy"))
            coverage = item.get("coverage_seconds", item.get("coverage", 0))
            samples = item.get("sample_count", item.get("count", item.get("samples", 0)))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            hour_start, energy = item[0], item[1]
            coverage = item[2] if len(item) > 2 else 0
            samples = item[3] if len(item) > 3 else 0
        else:
            continue
        if not _is_number(hour_start):
            continue
        points.append({
            "hour_start": hour_start,
            "energy_wh": energy if _is_number(energy) or energy is None else None,
            "coverage_seconds": coverage if _is_number(coverage) else 0,
            "sample_count": samples if _is_number(samples) else 0,
        })
    points.sort(key=lambda p: p["hour_start"])
    return points


def _bound_to_date_str(value):
    """Normalize a history-bounds value to an ISO date string, or None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(BERLIN_TZ).date().isoformat() if value.tzinfo else value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if _is_number(value):
        return datetime.fromtimestamp(value, BERLIN_TZ).date().isoformat()
    if isinstance(value, str):
        parsed = _parse_day_date(value)
        if parsed is not None:
            return parsed.isoformat()
        try:
            parsed_dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed_dt.astimezone(BERLIN_TZ).date().isoformat() if parsed_dt.tzinfo else parsed_dt.date().isoformat()
    return None


def _normalize_history_bounds(raw):
    """Normalize history_bounds() output to {"from": ..., "to": ...} or None.

    Accepts the backend contract -- a (earliest, latest) tuple of ISO date
    strings, (None, None) when empty -- plus dict shapes, defensively.
    """
    if raw is None:
        return None
    if isinstance(raw, dict):
        first = next((raw[k] for k in ("from", "start_date", "start", "earliest", "min", "first", "min_date") if k in raw), None)
        second = next((raw[k] for k in ("to", "end_date", "end", "latest", "max", "last", "max_date") if k in raw), None)
        first_str, second_str = _bound_to_date_str(first), _bound_to_date_str(second)
        return {"from": first_str, "to": second_str} if first_str and second_str else None
    if isinstance(raw, (tuple, list)) and len(raw) >= 2:
        first_str, second_str = _bound_to_date_str(raw[0]), _bound_to_date_str(raw[1])
        return {"from": first_str, "to": second_str} if first_str and second_str else None
    return None


def _history_bounds_for(store, points):
    """Available-history bounds, trusting the store when it offers them.

    Stores without history_bounds() fall back to deriving bounds from the
    returned points. A store-provided (None, None) means no history and is
    returned as None rather than derived from a filtered subset.
    """
    if hasattr(store, "history_bounds"):
        try:
            try:
                raw_bounds = store.history_bounds(tz="Europe/Berlin")
            except TypeError:
                raw_bounds = store.history_bounds()
        except Exception:
            # Authoritative source failed; do not misstate bounds from a
            # possibly filtered point set.
            return None
        return _normalize_history_bounds(raw_bounds)
    if not points:
        return None
    dates = [datetime.fromtimestamp(p["hour_start"], BERLIN_TZ).date().isoformat()
             for p in points if _is_number(p.get("hour_start"))]
    return {"from": min(dates), "to": max(dates)} if dates else None


class HoymilesHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, coordinator, production_store=None):
        self.coordinator = coordinator
        self.production_store = production_store
        super().__init__(address, HoymilesHandler)


class HoymilesHandler(BaseHTTPRequestHandler):
    server_version = "HoymilesLocal/1.0"

    def log_message(self, format, *args):
        print("%s - %s" % (self.address_string(), format % args), file=sys.stderr)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self._send_bytes(200, "text/html; charset=utf-8", PAGE.encode())
        elif parsed.path == "/api/production":
            self._handle_production(parsed)
        elif parsed.path in ("/api/data", "/api/refresh"):
            self._send_json(self.server.coordinator.snapshot())
        else:
            self._send_json({"error": "Not found"}, 404)

    def _handle_production(self, parsed):
        """Read-only production JSON; never contacts the inverter."""
        store = getattr(self.server, "production_store", None)
        if store is None:
            self._send_json({"error": "Production data is not configured."}, 503)
            return
        params = parse_qs(parsed.query, keep_blank_values=True)
        views = params.get("view", [])
        if len(views) != 1 or views[0] not in ("day", "hourly"):
            self._send_json({"error": "Query parameter 'view' must be 'day' or 'hourly'."}, 400)
            return
        if views[0] == "day":
            dates = params.get("date", [])
            if len(dates) > 1:
                self._send_json({"error": "Query parameter 'date' may appear at most once."}, 400)
                return
            if dates:
                day = _parse_day_date(dates[0])
                if day is None:
                    self._send_json({"error": "Query parameter 'date' must be a valid YYYY-MM-DD date."}, 400)
                    return
            else:
                day = datetime.now(BERLIN_TZ).date()
            epoch = datetime(day.year, day.month, day.day, tzinfo=BERLIN_TZ).timestamp()
            try:
                raw = store.day_series(epoch, tz="Europe/Berlin")
            except Exception as exc:
                self._send_json({"error": "Production data unavailable: %s" % exc}, 500)
                return
            self._send_json({
                "view": "day",
                "date": day.isoformat(),
                "timezone": "Europe/Berlin",
                "interval_seconds": 180,
                "points": _normalize_day_points(raw),
            })
            return
        # Hourly history: optional inclusive Europe/Berlin date bounds.
        # Schema: ?view=hourly[&from=YYYY-MM-DD][&to=YYYY-MM-DD]
        # Either bound may be omitted; omitting both means all history.
        # Malformed, duplicate, or reversed bounds are 400 before any store
        # access (and therefore never contact the inverter).
        from_values = params.get("from", [])
        to_values = params.get("to", [])
        if len(from_values) > 1:
            self._send_json({"error": "Query parameter 'from' may appear at most once."}, 400)
            return
        if len(to_values) > 1:
            self._send_json({"error": "Query parameter 'to' may appear at most once."}, 400)
            return
        start_date = None
        end_date = None
        if from_values:
            start_date = _parse_day_date(from_values[0])
            if start_date is None:
                self._send_json({"error": "Query parameter 'from' must be a valid YYYY-MM-DD date."}, 400)
                return
        if to_values:
            end_date = _parse_day_date(to_values[0])
            if end_date is None:
                self._send_json({"error": "Query parameter 'to' must be a valid YYYY-MM-DD date."}, 400)
                return
        if start_date is not None and end_date is not None and start_date > end_date:
            self._send_json({"error": "Query parameter 'from' must be on or before 'to'."}, 400)
            return
        try:
            if start_date is None and end_date is None:
                # Omit date kwargs entirely for fake-store compatibility.
                raw = store.hourly_history()
            else:
                kwargs = {"tz": "Europe/Berlin"}
                if start_date is not None:
                    kwargs["start_date"] = start_date.isoformat()
                if end_date is not None:
                    kwargs["end_date"] = end_date.isoformat()
                raw = store.hourly_history(**kwargs)
            points = _normalize_hourly_points(raw)
            bounds = _history_bounds_for(store, points)
        except Exception as exc:
            self._send_json({"error": "Production data unavailable: %s" % exc}, 500)
            return
        self._send_json({
            "view": "hourly",
            "timezone": "Europe/Berlin",
            "interval_seconds": 3600,
            "from": start_date.isoformat() if start_date is not None else None,
            "to": end_date.isoformat() if end_date is not None else None,
            "history_bounds": bounds,
            "points": points,
        })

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


def create_server(coordinator, host="0.0.0.0", port=8080, production_store=None):
    return HoymilesHTTPServer((host, port), coordinator, production_store=production_store)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", help="Inverter/DTUBI IP address")
    parser.add_argument("--local-addr", help="Pi address on the DTUBI subnet")
    parser.add_argument("--listen", default="0.0.0.0", help="Web interface listen address")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--snapshot", default=str(Path(__file__).parent / "data" / "last-reading.json"))
    parser.add_argument("--database", default=str(DEFAULT_DATABASE))
    parser.add_argument("--sample-interval", type=float, default=180.0)
    args = parser.parse_args()
    if args.sample_interval <= 0:
        parser.error("--sample-interval must be greater than zero")

    reader = HoymilesReader(args.host, args.local_addr)
    coordinator = RefreshCoordinator(
        reader.read,
        minimum_interval=MINIMUM_INVERTER_INTERVAL,
        snapshot_path=args.snapshot,
    )
    store = ProductionStore(args.database)
    store.rollup_closed_hours()
    store.prune_raw_samples()
    sampler = ProductionSampler(coordinator, store, interval_seconds=args.sample_interval)
    server = create_server(coordinator, args.listen, args.port, production_store=store)
    sampler.start()
    print(f"Hoymiles web interface: http://{args.listen}:{args.port}/", flush=True)
    print(f"Automatic production samples every {args.sample_interval:g} seconds; minimum inverter request interval is 35 seconds.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        sampler.close()
        server.server_close()
        store.close()


if __name__ == "__main__":
    main()
