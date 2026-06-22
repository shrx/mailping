#!/usr/bin/env python3
"""mailping receiver — dump the FULL FindMy report history for our beacons.

A diagnostic sibling of poll.py. Where poll.py calls fetch_location (which keeps
only sorted(reports)[-1] = the single newest report per key, discarding the rest),
this calls fetch_location_history and prints EVERY report from every key as one
flat list sorted by detection timestamp, with nothing discarded. Use it to inspect
rotation/sighting timing, finder cadence, confidence and accuracy — the detail
poll.py throws away.

Read-only: it does NOT touch state.json, so it can't disturb poll.py's mail
detection. Like poll.py it sends exactly ONE sequential request for all 96 keys
(< the ~290/request cap FindMy.py observes) — but it is still a FindMy query, so don't hammer it.
Background: https://github.com/malmeloo/FindMy.py/issues/99

Prereq: run receiver/login.py once to create account.json.
Run:     python receiver/poll_full_history.py
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import aiohttp

from findmy import KeyPair
from findmy.reports import AppleAccount

REPO = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
KEYS_JSON = REPO / "keys_private.json"      # SECRET: our 96 private keys
ACCOUNT_JSON = HERE / "account.json"        # SECRET: FindMy session


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def load_keys() -> list[KeyPair]:
    data = json.loads(KEYS_JSON.read_text())
    return [KeyPair.from_b64(b64) for b64 in data["private_keys_b64"]]


def dump_history(acc: AppleAccount, keys: list[KeyPair]) -> None:
    # full history per key: dict[key, list[LocationReport]] — nothing discarded
    results = acc.fetch_location_history(keys)
    if not isinstance(results, dict):
        results = {keys[0]: results}

    # flatten every report from every key, decrypt, then sort by detection time
    rows = []
    for key, reports in results.items():
        if not reports:
            continue
        kid = key.hashed_adv_key_b64
        for report in reports:
            if not report.is_decrypted:
                if not report.can_decrypt:
                    continue
                report.decrypt(key)
            rows.append((report, kid))

    rows.sort(key=lambda r: r[0].timestamp)
    for report, kid in rows:
        counter = report.status & 0x3F
        battery = report.status >> 6
        print(
            f"{report.timestamp:%Y-%m-%d %H:%M:%S} @ "
            f"{report.latitude:.4f},{report.longitude:.4f} "
            f"key={kid} counter={counter} batt={battery} "
            f"acc={report.horizontal_accuracy}m conf={report.confidence}",
            flush=True,
        )


def main() -> int:
    if not ACCOUNT_JSON.exists():
        print("No account.json — run receiver/login.py first.", file=sys.stderr)
        return 1

    acc = AppleAccount.from_json(ACCOUNT_JSON)
    keys = load_keys()
    log(f"loaded {len(keys)} keys; account={acc.account_name}")

    try:
        dump_history(acc, keys)
    except (TimeoutError, aiohttp.ClientError) as e:
        # transient network/FindMy-gateway issue — exit cleanly, no retry
        log(f"network error reaching FindMy: {e!r} — try again later")
        return 1
    acc.to_json(ACCOUNT_JSON)
    return 0


if __name__ == "__main__":
    sys.exit(main())
