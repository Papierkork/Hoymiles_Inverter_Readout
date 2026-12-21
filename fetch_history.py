"""Fetch and summarize Hoymiles DTUBI history over the local TCP protocol.

Requires the project's .venv with hoymiles-wifi installed.
Read-only: sends history requests and writes JSON/CSV locally; does not change
inverter settings.
"""

import argparse
import asyncio
import csv
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from google.protobuf.json_format import MessageToDict
from hoymiles_wifi import const
from hoymiles_wifi.dtu import DTU
from hoymiles_wifi.hoymiles import is_encrypted_dtu
from hoymiles_wifi.protobuf import AppGetHistPower_pb2


async def fetch_pages(host, local_addr, pages_count=None):
    dtu = DTU(host, local_addr=local_addr)
    info = await dtu.async_app_information_data()
    if info is None:
        raise RuntimeError(f"No app-information response from {host}")
    dtu.dtu_time_offset = info.timestamp - round(time.time())
    dtu.is_encrypted = bool(is_encrypted_dtu(info.dtu_info.dfs))
    dtu.enc_rand = info.dtu_info.enc_rand

    pages = []
    for cp in range(pages_count or 2):
        request = AppGetHistPower_pb2.AppGetHistPowerResDTO()
        request.cp = cp
        request.offset = const.OFFSET
        request.requested_time = dtu._request_time()
        request.requested_day = 0
        response = await dtu.async_send_request(
            const.CMD_APP_GET_HIST_POWER_RES,
            request,
            AppGetHistPower_pb2.AppGetHistPowerReqDTO,
        )
        if response is None:
            raise RuntimeError(f"No history response for page {cp}")
        pages.append(MessageToDict(response))
    return pages


def summarize(pages):
    result = []
    for page_number, page in enumerate(pages):
        values = page.get("powerArray", [])
        result.append({
            "page": page_number,
            "samples": len(values),
            "metadata": {k: v for k, v in page.items() if k != "powerArray"},
            "nonzero_samples": sum(value != 0 for value in values),
            "max_raw": max(values) if values else None,
            "sum_raw": sum(values),
            "first_values": values[:10],
            "last_values": values[-10:],
        })
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("host")
    parser.add_argument("--local-addr")
    parser.add_argument("--pages", type=int, default=2)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    pages = asyncio.run(fetch_pages(args.host, args.local_addr, args.pages))
    output = args.output or Path("data") / "hoymiles-history.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(pages, indent=2) + "\n")
    print(json.dumps({
        "output": str(output),
        "retrieved_at_utc": datetime.now(timezone.utc).isoformat(),
        "pages": summarize(pages),
    }, indent=2))


if __name__ == "__main__":
    main()
