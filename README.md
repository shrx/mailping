# mailping

A FindMy mailbox sensor. It pings your phone when mail lands by detecting
mailbox-hinge motion and surfacing it through the FindMy (AirTag) network,
with no proprietary hardware required on the sensor side.

A LIS3DH accelerometer wakes an nRF51822 on motion; the nRF broadcasts an
AirTag-compatible BLE advert whose status byte carries an event counter. Passing
iPhones relay it to the FindMy servers, and a host running FindMy.py queries and
decrypts the reports in pure Python (no Mac), detects the counter change, and
reports "mail arrived".

```
[Mailbox hinge moves]
        |
        v
   LIS3DH --INT--> nRF51822 --BLE adv--> passing iPhones --> FindMy servers
 (motion irq)      (counter++)                                       |
                                                    query + decrypt (Python)
                                                                    v
                                              host: FindMy.py + anisette
                                                                    | counter changed
                                                                    v
                                                      log now -> (ntfy/HA later)
```

## Hardware

Board: WCMCU-8223 (a clone of the CJMCU-8223): nRF51822-QFAA + LIS3DH.

| Item | Value |
|---|---|
| MCU | nRF51822 xxAA, 256 kB flash / 16 kB RAM |
| LIS3DH bus | I2C (TWI): SCL = P0.07, SDA = P0.06, 100 kHz |
| LIS3DH I2C address | 0x19 (SA0 tied high) |
| LIS3DH INT1 -> nRF | P0.01 (motion interrupt) |
| LEDs | P0.23, P0.24 |
| Programming | SWD pads (SWDIO / SWCLK / GND / VCC) |

The pin map lives in `firmware/boards/wcmcu8223.h` and is selected with
`BOARD=WCMCU8223`.

## Motion detection

The LIS3DH wakes the nRF on either a jolt (high-pass filter: taps/vibration) or a
6D orientation change. The 6D path counts only when the *dominant* gravity axis
(the face pointing along gravity) changes, which ignores sensor noise when the
board rests near a threshold angle. The rest orientation is captured at boot, so
detection works from any mounting orientation.

Limitation: an accelerometer cannot sense rotation about the gravity vector (yaw).
So a slow flap rotation purely about the current vertical axis won't register on
the orientation path — though a fast/jerky one may still trip the jolt detector.
In practice this is a non-issue: mount the sensor so a horizontal hinge tilts the
board onto a different face as the flap swings.

## Repository layout

```
firmware/            nRF51822 BLE beacon firmware (C)
  main.c             beacon + motion-trigger logic
  boards/            board headers; wcmcu8223.h is this project's board
  battery_service/   battery measurement
  Makefile, *.ld, sdk_config.h
receiver/            Python poller (FindMy.py)
  login.py           one-time FindMy login -> account.json
  poll.py            poll FindMy, detect counter bumps
  scan.py            local BLE sanity check (no FindMy account)
keygen.py            generate the keypairs (keys.h + keys_private.json)
```

## Prerequisites (not in this repo)

Two large dependencies are intentionally not committed; download them into
`vendor/` (the Makefile finds them via `BLE_ROOT`):

- Nordic nRF5 SDK 12.3.0 -> `vendor/nRF5_SDK_12.3.0_d7731ad/`
  https://developer.nordicsemi.com/nRF5_SDK/nRF5_SDK_v12.x.x/nRF5_SDK_12.3.0_d7731ad.zip
- GNU Arm Embedded toolchain (gcc-arm-none-eabi 7-2018-q2, Linux x86_64) -> `vendor/gcc-arm-none-eabi-7-2018-q2-update/`
  https://developer.arm.com/-/media/Files/downloads/gnu-rm/7-2018q2/gcc-arm-none-eabi-7-2018-q2-update-linux.tar.bz2

Python >= 3.10. Install the Python dependencies:

```
pip install -r requirements.txt
```

## Build and flash the firmware

The keys are generated, not committed (see below) -- generate them first, then build:

```
# 1. Generate a matched key set (writes firmware/keys.h + keys_private.json)
python keygen.py --keys-h firmware/keys.h --private-json keys_private.json

# 2. Build (BOARD defaults to WCMCU8223)
make -C firmware BLE_ROOT="$PWD/vendor"
```

The build produces `firmware/_build/nrf51822_xxac.hex`.

Flash it to the nRF51822 over SWD with any programmer (J-Link / nrfjprog, OpenOCD
with an SWD adapter, etc.). The S130 SoftDevice must be on the chip before the app
will run:

- First time / full flash: mass-erase, program the SoftDevice
  (`<SDK>/components/softdevice/s130/hex/s130_nrf51_2.0.1_softdevice.hex`), then
  program the app hex (`firmware/_build/nrf51822_xxac.hex`).
- App-only update: program just the app hex and reset (keep the SoftDevice).

## Run the receiver

```
# One-time: log into the FindMy account, completes 2FA, writes account.json
python receiver/login.py

# Poll once, or loop. Defaults to 30 min; refuses intervals under 15 min.
python receiver/poll.py
python receiver/poll.py --loop          # every 30 min
python receiver/poll.py --loop 3600     # hourly

# Local BLE check that the beacon is actually advertising (no FindMy account):
python receiver/scan.py [seconds]
```

Note on polling frequency: query conservatively. `poll.py` defaults to 30 min,
enforces a 15 min floor, adds jitter, and sends one sequential request per poll.
Background: https://github.com/malmeloo/FindMy.py/issues/99

## Keys

`keys.h` (firmware, public keys) and `keys_private.json` (receiver, private keys)
are a single matched set produced together by `keygen.py`. They are not committed:
each deployment generates its own set, and the private half is a secret. The
firmware rotates one key per day through the fixed list (plus an extra advance per
motion event and per battery-level change), so 96 keys wrap in ~96 idle days; the
receiver queries all of them each
poll. Regenerating the
keys means re-flashing the firmware and re-deploying `keys_private.json` together.

## Credits

This project builds on the following work:

- dakhnod/FakeTag (https://github.com/dakhnod/FakeTag), MIT: the firmware in
  `firmware/` is a fork of FakeTag. The nRF5 SDK configuration, board headers,
  linker script, BLE/battery scaffolding, and AirTag status-byte protocol are
  reused; `firmware/main.c` is modified to trigger on LIS3DH accelerometer motion
  (hardware interrupt) instead of FakeTag's button input.
- malmeloo/FindMy.py (https://github.com/malmeloo/FindMy.py), MIT: the receiver
  library used by `receiver/`.
- seemoo-lab/openhaystack (https://github.com/seemoo-lab/openhaystack), AGPL-3.0:
  the advertisement-key scheme is reused (concept only; no code copied).
- Nordic nRF5 SDK 12.3.0, Nordic 5-clause license (usable only with Nordic ICs).
- Madhavagg/CJMCU-8223 (https://github.com/Madhavagg/CJMCU-8223): the WCMCU-8223
  pin map / wiring reference for `firmware/boards/wcmcu8223.h`.
- GNU Arm Embedded toolchain, GPLv3 + GCC Runtime Library Exception.
