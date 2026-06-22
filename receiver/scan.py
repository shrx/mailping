#!/usr/bin/env python3
"""Local BLE sanity check: is our beacon actually advertising?

Scans for FindMy "offline finding" adverts and matches them against our 96 keys.
Needs no FindMy account — pure Bluetooth. Confirms the firmware is TXing.

Run:  python receiver/scan.py [seconds] [--dedup on|off]

--dedup on  (default): print each device once, the first time its MAC is seen.
--dedup off: print every advert received, so you can watch the ~2 s TX cadence.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import AsyncIterator

from findmy import KeyPair
from findmy.scanner import OfflineFindingDevice, OfflineFindingScanner

REPO = Path(__file__).resolve().parent.parent
KEYS_JSON = REPO / "keys_private.json"


async def iter_adverts(
    scanner: OfflineFindingScanner, seconds: float, dedup: bool
) -> AsyncIterator[OfflineFindingDevice]:
    """Yield offline-finding adverts for `seconds`.

    With dedup, a MAC is yielded only the first time it's seen (the library's
    own scan_for behaviour); without it, every received advert is yielded. We
    drive the scanner's primitives directly because scan_for can't disable dedup.
    """
    await scanner._start_scan()
    stop_at = asyncio.get_running_loop().time() + seconds
    seen: set[str] = set()
    try:
        time_left = stop_at - asyncio.get_running_loop().time()
        while time_left > 0:
            try:
                dev = await scanner._wait_for_device(time_left)
            except asyncio.TimeoutError:
                break
            if dev is not None:
                if dedup:
                    if dev.mac_address in seen:
                        time_left = stop_at - asyncio.get_running_loop().time()
                        continue
                    seen.add(dev.mac_address)
                yield dev
            time_left = stop_at - asyncio.get_running_loop().time()
    finally:
        await scanner._stop_scan()


async def main(seconds: float, dedup: bool) -> int:
    data = json.loads(KEYS_JSON.read_text())
    keys = [KeyPair.from_b64(b) for b in data["private_keys_b64"]]
    mode = "dedup on (one line per MAC)" if dedup else "dedup off (every advert)"
    print(f"loaded {len(keys)} keys; scanning {seconds:.0f}s, {mode}...")

    scanner = await OfflineFindingScanner.create()
    total = 0
    ours = 0
    async for dev in iter_adverts(scanner, seconds, dedup):
        total += 1
        ts = dev.detected_at.strftime("%H:%M:%S.%f")[:-3]
        match = next((i for i, k in enumerate(keys) if dev.is_from(k)), None)
        if match is not None:
            ours += 1
            print(f"  [{ts}] *** OURS key#{match}: mac={dev.mac_address} rssi={dev.rssi} "
                  f"status=0x{dev.status:02x} (counter={dev.status & 0x3F}, "
                  f"batt={dev.status >> 6})")
        else:
            print(f"  [{ts}] (other OF device) mac={dev.mac_address} rssi={dev.rssi}")

    unit = "advert(s)" if not dedup else "device(s)"
    print(f"\ndone: {total} offline-finding {unit} seen, {ours} matched OUR keys.")
    if ours == 0:
        print("=> our beacon was NOT heard: not advertising or out of range.")
    return 0


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Local BLE check for our beacon.")
    p.add_argument("seconds", nargs="?", type=float, default=20,
                   help="scan duration in seconds (default 20)")
    p.add_argument("--dedup", choices=("on", "off"), default="on",
                   help="on: one line per MAC (default); off: every advert")
    args = p.parse_args()
    raise SystemExit(asyncio.run(main(args.seconds, args.dedup == "on")))
