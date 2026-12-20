#!/usr/bin/env python3
"""Read live data from a Hoymiles HMS-800W-2T over the local network.

No internet required — talks protobuf directly to the inverter's built-in
WiFi DTU on TCP port 10081.

Setup:
    python3 -m venv .venv && source .venv/bin/activate
    pip install hoymiles-wifi

Find the inverter's IP in your router's DHCP client list, then:
    python3 read_inverter.py <INVERTER_IP>

Untested against real hardware in this repo — verify on site.
"""

import asyncio
import sys
import time

try:
    from hoymiles_wifi.dtu import DTU
    from hoymiles_wifi.hoymiles import is_encrypted_dtu
except ImportError:
    sys.exit("Missing dependency: pip install hoymiles-wifi "
             "(or activate the project venv: source .venv/bin/activate)")


async def main(host: str) -> None:
    dtu = DTU(host)

    # Handle firmware that encrypts the local link (V01.x) and a skewed DTU clock.
    info = await dtu.async_app_information_data()
    if info is None:
        sys.exit(f"No response from {host}:10081 — check the IP and that the "
                 "inverter is on your LAN.")
    dtu.dtu_time_offset = info.timestamp - round(time.time())
    dtu.is_encrypted = bool(is_encrypted_dtu(info.dtu_info.dfs))
    dtu.enc_rand = info.dtu_info.enc_rand

    data = await dtu.async_get_real_data_new()
    print(data)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(f"usage: {sys.argv[0]} <INVERTER_IP>")
    asyncio.run(main(sys.argv[1]))