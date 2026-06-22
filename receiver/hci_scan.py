#!/usr/bin/env python3
"""100% duty-cycle passive LE scanner (raw HCI), for measuring advert cadence.

Grabs the adapter on an exclusive HCI user channel and runs its own passive LE
scan with scan window == scan interval -- the radio listens continuously, with
the controller's duplicate filter off. This bypasses BlueZ entirely (no BR/EDR
inquiry, no DBus coalescing, no library dedup) and makes the *receiver*
effectively lossless. So it isolates publisher from subscriber: if our 2 s beacon
still shows gaps here, the beacon is skipping transmissions; if the gaps vanish,
the earlier gaps were host scan-duty-cycle misses.

Needs root and exclusive use of the adapter: binding the user channel detaches
bluetoothd while this runs, and the adapter is handed back on exit. Stdlib only --
run under plain sudo:

    sudo python3 receiver/hci_scan.py                 # Apple offline-finding only
    sudo python3 receiver/hci_scan.py --mac FE:97:CE  # one MAC (prefix ok)
    sudo python3 receiver/hci_scan.py --all           # every advert
    sudo python3 receiver/hci_scan.py --receivers     # nearby Apple devices that could relay

Each advert prints one timestamped line; consecutive timestamps for one MAC show
the true cadence. For Apple OF adverts it also reconstructs the advertised public
key (MAC + payload) so you can match it against keys_private.json.

If the user channel won't open ("Address already in use"), bluetoothd still holds
the adapter -- `sudo systemctl stop bluetooth` and retry.
"""
from __future__ import annotations

import argparse
import ctypes
import fcntl
import os
import socket
import struct
import sys
from datetime import datetime

# CPython's socket.bind() for BTPROTO_HCI can't set hci_channel, so we bind the
# user channel through libc with a hand-packed sockaddr_hci.
_libc = ctypes.CDLL("libc.so.6", use_errno=True)
_libc.bind.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
_libc.bind.restype = ctypes.c_int

AF_BLUETOOTH = getattr(socket, "AF_BLUETOOTH", 31)
BTPROTO_HCI = getattr(socket, "BTPROTO_HCI", 1)
HCI_CHANNEL_USER = getattr(socket, "HCI_CHANNEL_USER", 1)
HCIDEVUP = 0x400448C9     # _IOW('H', 201, int)
HCIDEVDOWN = 0x400448CA   # _IOW('H', 202, int)

# HCI command opcodes (OGF << 10 | OCF)
OP_RESET = 0x0C03
OP_SET_EVENT_MASK = 0x0C01
OP_LE_SET_EVENT_MASK = 0x2001
OP_LE_SET_SCAN_PARAMS = 0x200B
OP_LE_SET_SCAN_ENABLE = 0x200C

APPLE_COMPANY = 0x004C
OF_APPLE_TYPE = 0x12      # Apple manufacturer-data subtype: offline finding

# Continuity subtypes emitted only by full Find My "finder" devices
# (iPhone / iPad / Mac / Watch / Apple TV / HomePod) -- the things that can relay
# a beacon to Apple. Bare accessories are excluded: they never relay -- AirTag
# (0x12 Find My), AirPods (0x07 proximity pairing), HomeKit (0x06).
CONTINUITY_NAMES = {
    0x05: "AirDrop",
    0x08: "HeySiri",
    0x09: "AirPlayTarget",
    0x0A: "AirPlaySource",
    0x0C: "Handoff",
    0x0D: "TetherTarget",
    0x0E: "TetherSource",
    0x0F: "NearbyAction",
    0x10: "NearbyInfo",
}
FINDER_TYPES = frozenset(CONTINUITY_NAMES)


def _send(sock, opcode, params=b""):
    sock.send(bytes([0x01]) + struct.pack("<H", opcode) + bytes([len(params)]) + params)


def _wait_status(sock, opcode, timeout=2.0):
    """Read events until the Command Complete/Status for `opcode`; return its status byte."""
    sock.settimeout(timeout)
    try:
        while True:
            pkt = sock.recv(300)
            if len(pkt) < 3 or pkt[0] != 0x04:        # HCI event packet
                continue
            evt, plen = pkt[1], pkt[2]
            p = pkt[3:3 + plen]
            if evt == 0x0E and len(p) >= 4 and (p[1] | (p[2] << 8)) == opcode:
                return p[3]      # Command Complete: num_cmd, opcode(2), status, ...
            if evt == 0x0F and len(p) >= 4 and (p[2] | (p[3] << 8)) == opcode:
                return p[0]      # Command Status: status, num_cmd, opcode(2)
    except socket.timeout:
        return None


def _apple_payload(ad: bytes):
    """Walk the AD structure; return the Apple manufacturer payload (after company id) or None."""
    i = 0
    while i + 1 < len(ad):
        length = ad[i]
        if length == 0 or i + 1 + length > len(ad):
            break
        ad_type = ad[i + 1]
        value = ad[i + 2:i + 1 + length]
        if ad_type == 0xFF and len(value) >= 2 \
                and value[0] == (APPLE_COMPANY & 0xFF) and value[1] == (APPLE_COMPANY >> 8):
            return value[2:]
        i += 1 + length
    return None


def _continuity_types(apple: bytes):
    """Apple packs several messages in one payload, each type|len|value.
    Walk them and return the list of subtype bytes present."""
    types = []
    i = 0
    while i + 1 < len(apple):
        types.append(apple[i])
        i += 2 + apple[i + 1]
    return types


def _emit(addr_le: bytes, ad: bytes, rssi: int, mac_filter: str, show_all: bool,
          receivers: bool, seen: set):
    mac = ":".join(f"{b:02X}" for b in addr_le[::-1])     # HCI address is little-endian
    apple = _apple_payload(ad)

    if receivers:
        # potential Find My relays: Apple devices emitting a finder-class subtype
        finder = [t for t in (_continuity_types(apple) if apple is not None else [])
                  if t in FINDER_TYPES]
        if not finder:
            return
        if mac_filter and not mac.startswith(mac_filter):
            return
        seen.add(mac)
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        via = ",".join(CONTINUITY_NAMES[t] for t in finder)
        print(f"[{ts}] RCVR  mac={mac} rssi={rssi} via={via} (distinct addrs: {len(seen)})")
        return

    is_of = apple is not None and len(apple) >= 2 and apple[0] == OF_APPLE_TYPE
    if not (show_all or is_of):
        return
    if mac_filter and not mac.startswith(mac_filter):
        return
    ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    extra = ""
    data = ""
    if is_of:
        kind = "OF   "
        inner = apple[2:2 + apple[1]]        # status | key[6..27] | key[0]>>6 | hint
        data = inner.hex()
        if inner:
            st = inner[0]
            extra = f" status=0x{st:02x} (counter={st & 0x3f}, batt={st >> 6})"
        if len(inner) >= 24:
            a = addr_le[::-1]
            key0 = (inner[23] << 6) | (a[0] & 0x3F)
            pub = bytes([key0]) + a[1:6] + inner[1:23]
            extra += f" key={pub.hex()}"
    elif apple is not None:
        kind = "apple"
        data = apple.hex()
    else:
        kind = "other"
        data = ad.hex()      # full raw advertising payload (so test beacons/names show up)
    print(f"[{ts}] {kind} mac={mac} rssi={rssi}{extra} data={data}")


def main() -> int:
    p = argparse.ArgumentParser(description="100% duty passive LE scanner (raw HCI).")
    p.add_argument("--mac", default="", help="only show this address (prefix ok), case-insensitive")
    p.add_argument("--all", action="store_true", help="show all adverts, not just Apple offline-finding")
    p.add_argument("--receivers", action="store_true",
                   help="only Apple finder-class devices (iPhone/iPad/Mac/...) that could relay your beacon")
    p.add_argument("--index", "-i", type=int, default=0, help="HCI device index (default 0)")
    args = p.parse_args()
    mac_filter = args.mac.upper()
    dev = args.index

    # Detach the adapter from BlueZ: bring it down, then claim an exclusive user channel.
    ctrl = socket.socket(AF_BLUETOOTH, socket.SOCK_RAW, BTPROTO_HCI)
    try:
        fcntl.ioctl(ctrl, HCIDEVDOWN, dev)
    except OSError as e:
        print(f"error: cannot bring hci{dev} down: {e} (run with sudo?)", file=sys.stderr)
        return 1

    sock = socket.socket(AF_BLUETOOTH, socket.SOCK_RAW, BTPROTO_HCI)
    # Large receive buffer: at 100% duty with the duplicate filter off, the socket
    # gets every advert from every device in range. If the kernel buffer fills
    # before we drain it, reports are dropped silently -- which would look like
    # advert loss regardless of signal strength. SO_RCVBUFFORCE (root) bypasses
    # net.core.rmem_max.
    SO_RCVBUFFORCE = getattr(socket, "SO_RCVBUFFORCE", 33)
    try:
        sock.setsockopt(socket.SOL_SOCKET, SO_RCVBUFFORCE, 8 * 1024 * 1024)
    except OSError:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)
    # struct sockaddr_hci { unsigned short family, dev, channel; }
    sockaddr = struct.pack("<HHH", AF_BLUETOOTH, dev, HCI_CHANNEL_USER)
    if _libc.bind(sock.fileno(), sockaddr, len(sockaddr)) != 0:
        err = ctypes.get_errno()
        fcntl.ioctl(ctrl, HCIDEVUP, dev)
        print(f"error: cannot open user channel on hci{dev}: {os.strerror(err)}\n"
              "bluetoothd likely still holds the adapter -- "
              "`sudo systemctl stop bluetooth` and retry.", file=sys.stderr)
        return 1

    # interval == window == 0x0010 (10 ms) -> the radio listens continuously = 100% duty.
    # passive scan (0x00), public own address (0x00), accept-all filter policy (0x00).
    scan_params = struct.pack("<BHHBB", 0x00, 0x0010, 0x0010, 0x00, 0x00)
    seen: set = set()
    started = datetime.now()
    try:
        _send(sock, OP_RESET); _wait_status(sock, OP_RESET)
        _send(sock, OP_SET_EVENT_MASK, b"\xff\xff\xff\xff\xff\xff\xff\x3f")  # incl. LE Meta (bit 61)
        _wait_status(sock, OP_SET_EVENT_MASK)
        _send(sock, OP_LE_SET_EVENT_MASK, b"\xff" * 8)
        _wait_status(sock, OP_LE_SET_EVENT_MASK)
        _send(sock, OP_LE_SET_SCAN_PARAMS, scan_params)
        if _wait_status(sock, OP_LE_SET_SCAN_PARAMS):
            print("warning: LE Set Scan Parameters rejected", file=sys.stderr)
        _send(sock, OP_LE_SET_SCAN_ENABLE, b"\x01\x00")     # enable, duplicate filter OFF
        if _wait_status(sock, OP_LE_SET_SCAN_ENABLE):
            print("warning: LE Set Scan Enable rejected", file=sys.stderr)

        if mac_filter:
            flt = f"mac={mac_filter}"
        elif args.receivers:
            flt = "Apple finder-class devices (potential relays)"
        elif args.all:
            flt = "all adverts"
        else:
            flt = "Apple offline-finding"
        print(f"100% duty passive LE scan on hci{dev} ({flt}); Ctrl-C to stop...", file=sys.stderr)

        sock.settimeout(None)
        while True:
            pkt = sock.recv(300)
            if len(pkt) < 3 or pkt[0] != 0x04 or pkt[1] != 0x3E:   # LE Meta Event
                continue
            ev = pkt[3:3 + pkt[2]]
            if not ev or ev[0] != 0x02:        # LE Advertising Report subevent
                continue
            num = ev[1]
            i = 2
            for _ in range(num):
                if i + 9 > len(ev):
                    break
                i += 1                          # event type
                i += 1                          # address type
                addr = ev[i:i + 6]; i += 6
                dlen = ev[i]; i += 1
                ad = ev[i:i + dlen]; i += dlen
                if i >= len(ev):
                    break
                rssi = ev[i]; i += 1
                _emit(addr, ad, rssi - 256 if rssi >= 128 else rssi,
                      mac_filter, args.all, args.receivers, seen)
    except KeyboardInterrupt:
        if args.receivers:
            elapsed = (datetime.now() - started).total_seconds()
            print(f"\n{len(seen)} distinct finder-class addresses in {elapsed:.0f}s "
                  "(addresses rotate, so this overcounts devices).", file=sys.stderr)
    finally:
        try:
            _send(sock, OP_LE_SET_SCAN_ENABLE, b"\x00\x00")    # disable scan
        except OSError:
            pass
        sock.close()
        try:
            fcntl.ioctl(ctrl, HCIDEVUP, dev)                   # hand the adapter back to BlueZ
        except OSError:
            pass
        ctrl.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
