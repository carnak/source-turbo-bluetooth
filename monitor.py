# /// script
# requires-python = ">=3.10"
# dependencies = ["bleak>=0.22"]
# ///
"""Watch an ExtractCraft Source Turbo over Bluetooth LE (read-only).

The official app is gone from the App Store. This speaks the same protocol,
taken from the Android app (com.newsource.newsource.app 1.1.0):

  service  b21f585d-2b94-4c17-89ef-ad65d1dfff00   (advertised; name "Src_XXXX")
  ff06 status   notify   byte0 temp F, byte2 minutes left, byte4 vacuum %,
                         byte6 fault, byte7 action (0 = stopped)
  ff03 "temp"   read     really the altitude setting: 97 = sea level ... 105 = 8,000 ft
  ff05 action   write    1 = start, 0 = stop   (not used here: this tool never writes)
  ff01 recipe, ff02 mode, ff04 time, ff07 cycles, ff08 rname, ff09 device_name

The app only ever looked at bytes 0/2/4/6/7, so the odd bytes may be high bytes
of 16-bit values; every line prints the raw bytes so that can be checked.
The temperature is the base's own estimate (the manual: ~100-105 F while
ethanol is still boiling off, rising once it is gone), not a probe in the liquid.

  uv run monitor.py                 scan, connect to the first Source, watch
  uv run monitor.py --alert 115     beep when the temperature reaches 115 F
  uv run monitor.py --dump          also print every characteristic once
  uv run monitor.py --address AA:BB:CC:DD:EE:FF
Each reading is appended to source-log.csv.
"""

import argparse
import asyncio
import csv
import datetime as dt
import sys
from pathlib import Path

from bleak import BleakClient, BleakScanner

BASE = "b21f585d-2b94-4c17-89ef-ad65d1dfff{:02x}"
SERVICE = BASE.format(0)
STATUS = BASE.format(6)
ALTITUDE = BASE.format(3)
NAMES = {1: "recipe", 2: "mode", 3: "altitude", 4: "time", 5: "action",
         6: "status", 7: "cycles", 8: "rname", 9: "device_name"}


def decode_status(b: bytes) -> dict | None:
    if len(b) < 8:
        return None
    return {"temp_f": b[0], "time_left_min": b[2], "vacuum_pct": b[4],
            "fault": b[6], "running": b[7] != 0, "raw": b.hex(" ")}


def altitude_ft(b: bytes) -> str:
    if b and 97 <= b[0] <= 105:
        return f"{(b[0] - 97) * 1000} ft"
    return f"unknown code {b.hex(' ')}"


async def find_device(timeout: float):
    print(f"Scanning {timeout:.0f}s for a Source (plug it in; green light on)...")
    found = await BleakScanner.discover(timeout=timeout, return_adv=True)
    for dev, adv in found.values():
        uuids = [u.lower() for u in (adv.service_uuids or [])]
        name = adv.local_name or dev.name or ""
        if SERVICE in uuids or name.startswith("Src"):
            print(f"Found {name or '(no name)'} at {dev.address}, RSSI {adv.rssi}")
            return dev
    return None


class Watcher:
    def __init__(self, alert: float | None, log: Path):
        self.alert = alert
        self.alerted = False
        self.log = log
        self.last_raw = None
        new = not log.exists()
        self.fh = log.open("a", newline="")
        self.csv = csv.writer(self.fh)
        if new:
            self.csv.writerow(["time", "temp_f", "time_left_min", "vacuum_pct",
                               "fault", "running", "raw"])

    def handle(self, data: bytes, source: str):
        s = decode_status(bytes(data))
        if s is None:
            print(f"short status packet ({source}): {bytes(data).hex(' ')}")
            return
        now = dt.datetime.now().strftime("%H:%M:%S")
        state = "RUNNING" if s["running"] else "stopped"
        fault = f"  FAULT {s['fault']}" if s["fault"] else ""
        print(f"{now}  {s['temp_f']:>3} F  vacuum {s['vacuum_pct']:>3}%  "
              f"{s['time_left_min']:>3} min left  {state}{fault}   [{s['raw']}]")
        self.csv.writerow([dt.datetime.now().isoformat(timespec="seconds"), s["temp_f"],
                           s["time_left_min"], s["vacuum_pct"], s["fault"],
                           int(s["running"]), s["raw"]])
        self.fh.flush()
        if self.alert is not None:
            if s["temp_f"] >= self.alert and not self.alerted:
                self.alerted = True
                print(f"\a*** {s['temp_f']} F >= {self.alert:g} F: ethanol is "
                      f"probably nearly gone, check the crucible ***\a")
            elif s["temp_f"] < self.alert - 3:
                self.alerted = False


async def session(address, args, w: Watcher):
    disconnected = asyncio.Event()
    async with BleakClient(address, disconnected_callback=lambda _c: disconnected.set()) as client:
        print("Connected.")
        if args.dump:
            for svc in client.services:
                for ch in svc.characteristics:
                    if not ch.uuid.lower().startswith(BASE[:30]):
                        continue
                    n = int(ch.uuid[-2:], 16)
                    val = ""
                    if "read" in ch.properties:
                        try:
                            val = (await client.read_gatt_char(ch)).hex(" ")
                        except Exception as e:  # noqa: BLE001
                            val = f"(read failed: {e})"
                    print(f"  ff{n:02x} {NAMES.get(n, '?'):<12} {','.join(ch.properties):<28} {val}")
        try:
            print("Altitude setting:", altitude_ft(await client.read_gatt_char(ALTITUDE)))
        except Exception as e:  # noqa: BLE001
            print("Altitude read failed:", e)

        await client.start_notify(STATUS, lambda _c, d: w.handle(d, "notify"))
        # The unit may only notify on change; poll as well so a quiet stretch still logs.
        while not disconnected.is_set():
            try:
                await asyncio.wait_for(disconnected.wait(), timeout=args.interval)
            except asyncio.TimeoutError:
                try:
                    w.handle(await client.read_gatt_char(STATUS), "poll")
                except Exception:  # noqa: BLE001
                    pass  # status may be notify-only; notifications still arrive
    print("Disconnected.")


async def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--address", help="Bluetooth address of the Source (skips the name scan)")
    ap.add_argument("--alert", type=float, help="beep when temperature reaches this many F")
    ap.add_argument("--interval", type=float, default=15, help="poll seconds (default 15)")
    ap.add_argument("--scan", type=float, default=10, help="scan seconds (default 10)")
    ap.add_argument("--dump", action="store_true", help="print every characteristic once")
    ap.add_argument("--log", type=Path, default=Path("source-log.csv"))
    args = ap.parse_args()

    w = Watcher(args.alert, args.log)
    while True:
        address = args.address
        if not address:
            dev = await find_device(args.scan)
            if dev is None:
                print("No Source found; retrying in 5s (Ctrl+C to quit).")
                await asyncio.sleep(5)
                continue
            address = dev.address
        try:
            await session(address, args, w)
        except Exception as e:  # noqa: BLE001
            print(f"Connection error: {e}")
        print("Reconnecting in 5s...")
        await asyncio.sleep(5)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
