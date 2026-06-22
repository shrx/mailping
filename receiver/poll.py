#!/usr/bin/env python3
"""mailping receiver — poll FindMy for our beacons and detect mail.

Loads the 96 private keys, fetches the full FindMy report history for them, and
reads the AirTag status byte (6-bit motion counter + 2-bit battery). The motion
counter increments on every mailbox movement and only ever moves forward within a
boot, so its latest value = mail events since boot; an increase between polls = new
mail. Background: each report is a finder-phone sighting of one rotating key.

Reboot handling: the device resets the counter (and key index) to 0 on every boot,
and the same key gets reused across boots/cycles, so the raw history interleaves
multiple "sessions". We split sessions at reboots and only count within the current
one. A reboot shows up as the counter stepping BACKWARD from a low value: a genuine
6-bit wrap (...63->0) can only start near the top, so a decrease from below
WRAP_FLOOR can't be a wrap and must be a reset. See current_session_start().

Prereq: run receiver/login.py once to create account.json.
Run:     python receiver/poll.py            # single pass
         python receiver/poll.py --loop      # poll every 30 min (default)
         python receiver/poll.py --loop 2700 # poll every 45 min

Polling frequency: query conservatively. Default 30 min, refuse anything under the
MIN_INTERVAL floor, add random jitter, and only ever send ONE sequential request
per poll (96 keys < the ~290/request cap FindMy.py observes). Mail isn't time-critical, so
err slow. Background: https://github.com/malmeloo/FindMy.py/issues/99
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import aiohttp

from findmy import KeyPair
from findmy.reports import AppleAccount, LocalAnisetteProvider

DEFAULT_INTERVAL = 1800     # 30 min — middle of the author's "fine" zone
MIN_INTERVAL = 900          # 15 min hard floor; refuse anything faster
JITTER_FRAC = 0.15          # +/- 15% random jitter so polls aren't robotic

COUNTER_MODULUS = 64        # status counter is 6 bits -> wraps 63 -> 0
WRAP_FLOOR = 58             # a counter decrease starting at/above this is the
                            # 6-bit wrap; below it, a decrease means a reboot.
                            # 64-58=6 = max missed motions tolerated at a real wrap.

REPO = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
KEYS_JSON = REPO / "keys_private.json"      # SECRET: our 96 private keys
ACCOUNT_JSON = HERE / "account.json"        # SECRET: FindMy session
STATE_JSON = HERE / "state.json"            # last-seen current-session counter


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def load_keys() -> list[KeyPair]:
    data = json.loads(KEYS_JSON.read_text())
    return [KeyPair.from_b64(b64) for b64 in data["private_keys_b64"]]


def load_state() -> dict:
    if STATE_JSON.exists():
        return json.loads(STATE_JSON.read_text())
    return {}


def save_state(state: dict) -> None:
    STATE_JSON.write_text(json.dumps(state, indent=2))


def current_session_start(records: list[dict]) -> int:
    """Index into time-sorted `records` where the current (latest) boot session
    begins. A reboot resets the motion counter to 0, so it shows up as the counter
    stepping backward from a value below WRAP_FLOOR (a real 63->0 wrap can only
    start near the top). The current session is everything after the LAST reboot."""
    start = 0
    for i in range(1, len(records)):
        prev_c, cur_c = records[i - 1]["cnt"], records[i]["cnt"]
        if cur_c < prev_c and prev_c < WRAP_FLOOR:
            start = i
    return start


def poll_once(acc: AppleAccount, keys: list[KeyPair], state: dict) -> None:
    # full history (every finder sighting of every key), flattened and time-sorted
    kid_to_index = {k.hashed_adv_key_b64: i for i, k in enumerate(keys)}
    results = acc.fetch_location_history(keys)
    if not isinstance(results, dict):
        results = {keys[0]: results}

    records = []
    for key, reports in results.items():
        if not reports:
            continue
        idx = kid_to_index.get(key.hashed_adv_key_b64, -1)
        for report in reports:
            if not report.is_decrypted:
                if not report.can_decrypt:
                    continue
                report.decrypt(key)
            records.append({"ts": report.timestamp, "idx": idx,
                            "cnt": report.status & 0x3F, "batt": report.status >> 6,
                            "kid": key.hashed_adv_key_b64,
                            "lat": report.latitude, "lon": report.longitude})

    if not records:
        log("no reports yet (beacon may not have been seen by any iPhone yet)")
        save_state(state)
        return
    records.sort(key=lambda r: r["ts"])

    # walk events in time order. The key changes on every rotation; classify each
    # by what the counter did: counter up = motion (mail); unchanged = periodic key
    # rotation; down from a low value = reboot (the 63->0 wrap stays near the top so
    # it reads as a motion). Repeated sightings of the same key are not new events.
    prev = None
    for r in records:
        if prev is not None and r["idx"] == prev["idx"] and r["cnt"] == prev["cnt"]:
            continue
        if prev is None:
            label = "first report"
        elif r["cnt"] < prev["cnt"] and prev["cnt"] < WRAP_FLOOR:
            label = "reboot detected"
        elif (r["cnt"] - prev["cnt"]) % COUNTER_MODULUS != 0:
            label = "motion detected"
        else:
            label = "periodic key rotation"
        log(f"{label:<21}  key={r['kid']} counter={r['cnt']} batt={r['batt']} "
            f"@ {r['ts']:%Y-%m-%d %H:%M:%S} ({r['lat']:.4f},{r['lon']:.4f})")
        prev = r

    # summary of this fetch
    n_keys = len({r["kid"] for r in records})
    newest = records[-1]
    log(f"{len(records)} report(s) across {n_keys} key(s); "
        f"newest counter={newest['cnt']} @ {newest['ts']:%H:%M:%S}")

    # new mail vs. the previous poll (persisted in state.json). The latest report's
    # counter is the device's current motion count: an increase = new mail; a drop
    # from a low value = a reboot since the last poll.
    counter = newest["cnt"]
    prev_count = state.get("counter")
    if prev_count is None:
        pass  # first poll: nothing to compare against, stay silent
    elif counter < prev_count and prev_count < WRAP_FLOOR:
        # report the actual pre-reboot counter from the fetched history, not the
        # stale last-poll value: records[start-1] is the prior session's last count.
        start = current_session_start(records)
        pre_reboot = records[start - 1]["cnt"] if start > 0 else prev_count
        log(f"*** device rebooted since last poll; {counter} new mail event(s) "
            f"(counter reset {pre_reboot}->{counter})")
    else:
        delta = (counter - prev_count) % COUNTER_MODULUS
        if delta > 0:
            log(f"*** MAIL? +{delta} new event(s) since last poll "
                f"(counter {prev_count}->{counter})")
        else:
            log(f"no new mail since last poll (counter unchanged at {counter})")
    state["counter"] = counter
    save_state(state)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", nargs="?", type=int, const=DEFAULT_INTERVAL,
                    metavar="SECS",
                    help=f"poll repeatedly every SECS seconds "
                         f"(default {DEFAULT_INTERVAL}; floor {MIN_INTERVAL}). "
                         f"Omit --loop for a single pass.")
    args = ap.parse_args()

    if args.loop is not None and args.loop < MIN_INTERVAL:
        print(f"Refusing --loop {args.loop}: minimum is {MIN_INTERVAL}s "
              f"({MIN_INTERVAL // 60} min) to avoid a FindMy account ban.",
              file=sys.stderr)
        return 2

    if not ACCOUNT_JSON.exists():
        print("No account.json — run receiver/login.py first.", file=sys.stderr)
        return 1

    acc = AppleAccount.from_json(ACCOUNT_JSON)
    keys = load_keys()
    log(f"loaded {len(keys)} keys; account={acc.account_name}")
    state = load_state()

    if args.loop:
        log(f"loop mode: ~{args.loop}s interval (+/-{int(JITTER_FRAC*100)}% jitter)")
        while True:
            try:
                poll_once(acc, keys, state)
            except Exception as e:  # keep the loop alive across transient errors
                log(f"poll error: {e!r}")
            # persist any refreshed session so we don't have to 2FA again
            acc.to_json(ACCOUNT_JSON)
            nap = args.loop * (1 + random.uniform(-JITTER_FRAC, JITTER_FRAC))
            log(f"sleeping {nap/60:.1f} min")
            time.sleep(nap)
    else:
        try:
            poll_once(acc, keys, state)
        except (TimeoutError, aiohttp.ClientError) as e:
            # transient network/FindMy-gateway issue — exit cleanly, no retry
            log(f"network error reaching FindMy: {e!r} — try again later")
            return 1
        acc.to_json(ACCOUNT_JSON)
    return 0


if __name__ == "__main__":
    sys.exit(main())
