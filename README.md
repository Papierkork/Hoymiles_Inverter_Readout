# Hoymiles_Solar_Readout

Reading data from a **Hoymiles HMS-800W-2T** microinverter **without an internet connection** — research notes and starter code.

## The key fact about this inverter

The **W** in `HMS-800W-2T` means the inverter has a **built-in WiFi DTU** (Hoymiles calls this the DTUBI). No external data-transfer unit is required, and the device exposes a **local TCP server on port 10081** speaking protobuf. All community tooling that reads this model does so directly over the LAN — no cloud, no Hoymiles account needed for the readout itself.

Confirmed by multiple independent sources:

- [`suaveolent/hoymiles-wifi`](https://github.com/suaveolent/hoymiles-wifi) — Python library, **tested with HMS-800W-2T**
- [`Eistee82/ioBroker.hoymiles`](https://github.com/Eistee82/ioBroker.hoymiles) — lists HMS-800W-2T as *Local (TCP) ✅ Tested*, "direct TCP/Protobuf connection on port 10081"
- [`DennisOSRM/hms-mqtt-publisher`](https://github.com/DennisOSRM/hms-mqtt-publisher) — Rust MQTT publisher, developed/tested on HMS-800W-2T
- [`henkwiedig/Hoymiles-DTU-Proto`](https://github.com/henkwiedig/Hoymiles-DTU-Proto) — reverse-engineered protobuf definitions
- [`ohAnd/dtuGateway`](https://github.com/OE9SAU/Hoymiles-dtuGateway) — ESP32/ESP8266 gateway firmware for the 2T series

## Reading order of preference

### 1. Direct local TCP/protobuf (recommended — zero extra hardware)

The inverter joins your home WiFi once (provisioning via the Hoymiles / S-Miles app, which talks to the device locally). After that it has a LAN IP and everything below works with the router possibly having **no WAN connection at all**.

**Option A — `hoymiles-wifi` Python library** (simplest):

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install hoymiles-wifi

# find the inverter's IP in your router's device list, then:
hoymiles-wifi --host <INVERTER_IP> --as-json get-real-data-new
```

Other useful commands: `get-config`, `get-grid-profile-decoded`, `network-info`, `get-alarm-list`, `app-get-hist-power`, `set-power-limit-temporary`, `turn-off-inverter`. See `read_inverter.py` in this repo for a scripted example.

**Option B — `hms-mqtt-publisher`** (Rust, Docker image `dennisosrm/hms-mqtt-publisher`): publishes all telemetry to MQTT (and Home Assistant via auto-discovery). Config is just the inverter IP + broker host; minimum update interval 30.5 s.

**Option C — Home Assistant / ioBroker integrations**: [`ha-hoymiles-wifi`](https://github.com/suaveolent/ha-hoymiles-wifi) (HACS custom component) or [`ioBroker.hoymiles`](https://github.com/Eistee82/ioBroker.hoymiles) — both read the local TCP link, no cloud required.

**Option D — custom code**: protobuf `.proto` definitions in [`henkwiedig/Hoymiles-DTU-Proto`](https://github.com/henkwiedig/Hoymiles-DTU-Proto); telemetry uses A311 messages. Port 10081, plain TCP.

### 2. ESP-based gateway firmware

[`ohAnd/dtuGateway`](https://github.com/OE9SAU/Hoymiles-dtuGateway) runs on an ESP32/ESP8266 and bridges the inverter's WiFi DTU to Homey/mqtt/etc. A community fork of OpenDTU ([itgrufti's fork](https://itgrufti.de/solar/monitoring/opendtu-fuer-hoymiles-w-serie-hms-800w-2t)) also added W-series support over the same TCP/protobuf port.

### 3. Modbus (only if a DTU-Pro controller is present)

If the installation happens to include a **DTU-Pro Gen3 / DTU-Pro-S** controller, it offers **Modbus TCP on port 502** over LAN (and Modbus RTU on its RS-485 terminals). The W-series inverter doesn't need a DTU, so this path is usually moot.

## What does NOT work for this model

- **Mainline OpenDTU / AhoyDTU**: they only support inverters reachable via the NRF24L01+ (HM series) or CMT2300A 868 MHz (HMS/HMT non-W) radio link. The WiFi-integrated "W" models are explicitly unsupported — don't buy radio hardware for this inverter.
- The **WB series** (sold as "HiFlow Pro") is a different animal: no TCP port, Bluetooth LE only. Not our model.

## Caveats (from the projects' own docs)

1. **Poll interval ≥ 32 s.** Polling faster than ~32 s can disrupt the DTU's cloud/app connection, and requests within ~30 s of the previous one return stale data (the DTU refreshes roughly every 30 s). If the inverter is *never* connected to the cloud this matters less, but stay ≥ 32 s anyway.
2. **Encrypted local traffic on newer firmware.** DTU firmware V01.x encrypts the local connection (AES-128-GCM). The `hoymiles-wifi` library and the ioBroker adapter detect this automatically via the `is-encrypted` command and fetch the device-specific `enc_rand`; a `dtu_time_offset` may be needed if the DTU clock is far off (common when it has been offline).
3. **Don't hammer the persistent power limit.** Frequent writes of the percentage power limit wear the EEPROM; use `set-power-limit-temporary` (firmware V01.01.01+) for zero-export control.
4. **A persistent local TCP connection can suppress cloud uploads** (the DTU skips an upload if it was queried recently). Irrelevant if you deliberately stay offline; ioBroker's "Cloud Relay" option exists for people who want both.

## Data available over the local link

- Per PV string: voltage, current, power, daily yield, total energy, status
- AC side: grid voltage/frequency, AC current, reactive power, power factor, temperature
- DTU: warnings/alarms list, WiFi RSSI, firmware version
- Commands: power limit (persistent % or temporary W in W), inverter on/off, restart, WiFi re-provisioning, historical power query

## Local web interface (on-demand)

`webapp.py` serves a small LAN page on port **8080**. It shows recent AC power,
daily energy, total energy, grid voltage/frequency/current/power factor/
temperature, and PV-string readings.

```bash
.venv/bin/python webapp.py 10.10.100.254 --local-addr 10.10.100.150
# Open http://192.168.178.65:8080/ from another device on the LAN
```

The page loads cached data without contacting the inverter. **Refresh**
button (`POST /api/refresh`) reads on demand, and a background sampler reads
every **3 minutes**. Both paths share the same coordinator lock and
**35-second minimum between attempts**. Concurrent refreshes share one
request, and the last successful reading is saved under `data/` so it survives
restarts. If the inverter is unreachable, the page reports `stale` and keeps
showing daily/total energy while live values become dashes; if no reading
exists, it reports `unavailable`.

### Production database and plots

`production.py` stores successful power readings in `data/hoymiles.db` (SQLite,
standard library only), one row per three-minute bucket. The web interface has
two local SVG plots, with no external libraries:

- **Today (3 min):** power for the current Europe/Berlin calendar day,
  00:00–24:00, resetting at local midnight. Missing intervals remain gaps.
- **Hourly history:** closed UTC hours, displayed in local time. Energy is
  calculated by trapezoidal integration of actual sample timestamps
  (`W × seconds / 3600`), split at hour boundaries. Gaps over six minutes are
  not bridged. Coverage seconds and sample counts show how complete each
  approximation is; missing data is never treated as zero. Use the **History
  range** dropdown to select All history, Today, Last 7 days, Last 30 days, or
  a Custom range. Custom range provides native From/To calendar pickers and an
  Apply button; both dates are inclusive Europe/Berlin calendar dates.

Raw samples are pruned after 48 hours only once their hour has been saved.
Saved hourly rows are final and remain indefinitely until manual truncation.
`GET /api/production?view=day` and `GET /api/production?view=hourly` read the
database without contacting the inverter. Hourly history accepts optional
`from=YYYY-MM-DD&to=YYYY-MM-DD` inclusive Europe/Berlin bounds; malformed,
duplicate, or reversed ranges return HTTP 400. Responses include the applied
range and available `history_bounds`.

To preview or perform manual truncation (run on the Pi):

```bash
.venv/bin/python truncate_history.py --keep-days 30
.venv/bin/python truncate_history.py --keep-days 30 --yes
```

The first command is a read-only dry run. `--keep-days N` keeps today plus the
preceding N−1 Europe/Berlin calendar days. Back up `data/hoymiles.db` first;
`--yes` deletes older raw and hourly rows in one transaction.

Run tests with:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

### Overnight Wi-Fi behavior

The Pi's `wpa_supplicant` and `dhcpcd` services are enabled, and the DTUBI
profile is stored by `wpa_supplicant`; this is intended to allow automatic
reconnection when the inverter's Wi-Fi returns. The web app itself does **not**
start Wi-Fi, reconnect, or control polling. Its background sampler attempts a
reading every three minutes through the same throttled coordinator as manual
refresh. If the inverter shuts off its Wi-Fi at night, refreshes will report
stale cached data until the DTUBI network is available again. Automatic
association after reboot remains to be tested with the inverter powered on.

## Sources

- https://github.com/suaveolent/hoymiles-wifi (library CLI + encryption details)
- https://github.com/suaveolent/ha-hoymiles-wifi (Home Assistant integration)
- https://github.com/DennisOSRM/hms-mqtt-publisher (MQTT publisher)
- https://github.com/Eistee82/ioBroker.hoymiles (model support matrix, port 10081, AES-128-GCM on V01.01.01)
- https://github.com/henkwiedig/Hoymiles-DTU-Proto (protobuf definitions)
- https://github.com/OE9SAU/Hoymiles-dtuGateway (ESP gateway for HMS-800W-2T)
- https://github.com/lumapu/ahoy/issues/1189 (why mainline OpenDTU/AhoyDTU don't support W models)
- https://hdev.pl/doc/Hoymiles_DTU_QuickApp_guide.pdf (DTU-Pro Modbus TCP/RTU)
- https://haag-automation.com/en/hoymiles-opendtu-hardware.html (series/radio overview)