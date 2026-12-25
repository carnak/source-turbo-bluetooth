"""Web monitor and controller for an ExtractCraft Source Turbo (runs on a Raspberry Pi).

Keeps a Bluetooth LE connection to the Source (found by its advertised service, reconnecting
whenever it drops), serves a dashboard and a small API, and can start and stop the machine
the way the old ExtractCraft app did: one byte to characteristic ff05, 1 = start (Normal
mode; the app had no Turbo), 0 = stop. engine.py decides batches, restarts and auto-stops.

  GET  /                     dashboard (static/index.html)
  GET  /api/status           connection, latest reading, run, batch, events
  GET  /api/history?hours=N  readings for the last N hours (max 24)
  GET  /logs, /logs/<file>   daily CSV logs
  GET  /healthz              "ok"
  POST /api/control          {"action": start|stop|batch_start|batch_continue|batch_end|settings,
                              "pin": "...", "minutes": N, "settings": {...}}
                             Stop and batch_end need no PIN; the rest do. Same-origin only.

Environment: PORT (8080), SOURCE_ADDRESS (pin one unit), DATA_DIR (CSV logs, ./logs),
STATE_DIR (runs, events, batch, PIN; ./state), HOST_NAMES (extra names the page may be
opened by, comma-separated; the Pi's own hostname, <hostname>.local, localhost and any IP
address are always accepted), DEMO=1 (a simulated machine that resets on its first pump
kicks like the unit this was written for; use other DATA_DIR/STATE_DIR), DEMO_SPEED (x faster).
"""

import asyncio
import collections
import csv
import datetime as dt
import hmac
import ipaddress
import logging
import os
import re
import secrets
import socket
import time
from pathlib import Path

from aiohttp import web
from bleak import BleakClient, BleakScanner

import engine as E

BASE = "b21f585d-2b94-4c17-89ef-ad65d1dfff{:02x}"
SERVICE = BASE.format(0)
STATUS = BASE.format(6)
ALTITUDE = BASE.format(3)
ACTION = BASE.format(5)

HERE = Path(__file__).resolve().parent
PORT = int(os.environ.get("PORT", "8080"))
PIN_ADDRESS = os.environ.get("SOURCE_ADDRESS") or None
DATA_DIR = Path(os.environ.get("DATA_DIR", HERE / "logs"))
STATE_DIR = Path(os.environ.get("STATE_DIR", HERE / "state"))
DEMO = os.environ.get("DEMO") == "1"
_HOST = socket.gethostname().lower()
HOST_NAMES = {"localhost", _HOST, _HOST + ".local"} | {
    h.strip().lower() for h in os.environ.get("HOST_NAMES", "").split(",") if h.strip()}
POLL_S = 15          # read status this often as well as taking notifications
HIST_EVERY_S = 5     # keep a history point at most this often unless something changed
HIST_HOURS = 24
CONFIRM_S = 8        # a start/stop must show in the status within this
LINK_STALE_S = 40    # "connected" but no reading for this long: the link is dead, drop it
GATT_TIMEOUT_S = 10  # a single read or write that takes longer than this has failed
ADAPTER = "/org/bluez/hci0"
PIN_TRIES, PIN_LOCK_S = 5, 300

log = logging.getLogger("source-turbo")
CSV_HEAD = ["time", "temp_f", "time_left_min", "vacuum_pct", "fault", "running", "raw"]


def decode_status(b: bytes) -> dict | None:
    # 16-bit little-endian temperature, minutes left and vacuum, then fault and action bytes.
    if len(b) < 8:
        return None
    return {"temp_f": b[0] | b[1] << 8, "time_left_min": b[2] | b[3] << 8, "vacuum_pct": b[4] | b[5] << 8,
            "fault": b[6], "running": b[7] != 0, "raw": b.hex(" ")}


def altitude_ft(b: bytes) -> int | None:
    return (b[0] - 97) * 1000 if b and 97 <= b[0] <= 105 else None


class State:
    def __init__(self, eng: E.Engine):
        self.eng = eng
        self.ble = "starting"      # starting|scanning|not_found|connecting|connected|error
        self.message = ""
        self.since = time.time()
        self.name = None
        self.address = None
        self.rssi = None
        self.altitude_ft = None
        self.reading = None        # latest decoded status + "ts"
        self.link = None           # BleLink/DemoLink while connected
        self.op_lock = asyncio.Lock()
        self.history = collections.deque(maxlen=HIST_HOURS * 3600 // HIST_EVERY_S + 500)
        self._last_hist = None

    def set(self, ble: str, message: str = ""):
        if ble != self.ble:
            self.since = time.time()
            log.info("bluetooth: %s %s", ble, message)
        self.ble, self.message = ble, message

    def record(self, data: bytes, how: str):
        r = decode_status(bytes(data))
        if r is None:
            log.warning("short status packet (%s): %s", how, bytes(data).hex(" "))
            return
        now = time.time()
        r["ts"] = now
        self.reading = r
        try:
            self.eng.on_reading(r)
        except Exception:  # noqa: BLE001  never lose the reading over a rule bug
            log.exception("engine failed on a reading")
        key = (r["temp_f"], r["time_left_min"], r["vacuum_pct"], r["fault"], r["running"])
        last = self._last_hist
        if last is None or key != last[1] or now - last[0] >= HIST_EVERY_S:
            self._last_hist = (now, key)
            self.history.append((round(now, 1), *key[:4], int(key[4])))
            write_csv(now, r)

    def load_history(self):
        cutoff = time.time() - HIST_HOURS * 3600
        for d in (dt.date.today() - dt.timedelta(days=1), dt.date.today()):
            f = DATA_DIR / f"source-{d.isoformat()}.csv"
            if not f.exists():
                continue
            with f.open(newline="") as fh:
                for row in csv.DictReader(fh):
                    try:
                        ts = dt.datetime.fromisoformat(row["time"]).timestamp()
                        if ts >= cutoff:
                            self.history.append((ts, int(row["temp_f"]), int(row["time_left_min"]),
                                                 int(row["vacuum_pct"]), int(row["fault"]),
                                                 int(row["running"])))
                    except (KeyError, ValueError):
                        continue
        log.info("loaded %d history points from logs", len(self.history))


def write_csv(ts: float, r: dict):
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        t = dt.datetime.fromtimestamp(ts)
        f = DATA_DIR / f"source-{t.date().isoformat()}.csv"
        new = not f.exists()
        with f.open("a", newline="") as fh:
            w = csv.writer(fh)
            if new:
                w.writerow(CSV_HEAD)
            w.writerow([t.isoformat(timespec="seconds"), r["temp_f"], r["time_left_min"],
                        r["vacuum_pct"], r["fault"], int(r["running"]), r["raw"]])
    except OSError as e:
        log.error("cannot write the CSV log: %s", e)


# ---------------------------------------------------------------- commands

async def execute(st: State, what: str, who: str) -> tuple[bool, str]:
    """Send start/stop and wait until the machine's status shows it. Never two at once."""
    async with st.op_lock:
        link = st.link
        if link is None:
            return False, "Not connected to the Source"
        try:
            st.record(await link.read_status(), "pre-" + what)
        except Exception as e:  # noqa: BLE001
            return False, f"Could not read the Source: {e}"
        r, want = st.reading, what == "start"
        if r["running"] == want:
            return True, "Already running" if want else "Already stopped"
        if want and r["fault"]:
            return False, f"The machine reports fault {r['fault']}"
        log.info("command %s (%s)", what, who)
        st.eng.note_command(what, who)
        ok, msg = False, ""
        try:
            await link.write_action(1 if want else 0)
            end = time.time() + CONFIRM_S
            while time.time() < end:
                await asyncio.sleep(0.5)
                st.record(await link.read_status(), "confirm")
                if st.reading["running"] == want:
                    ok, msg = True, "Running" if want else "Stopped"
                    break
            else:
                msg = f"the machine did not {'start' if want else 'stop'} within {CONFIRM_S} s"
        except Exception as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {e}"
        finally:
            st.eng.command_done(what, who, ok, msg)
        log.info("command %s: %s %s", what, "ok" if ok else "FAILED", msg)
        return ok, msg


async def control_loop(st: State):
    """Carry out what the engine asks for (restarts, auto-stops)."""
    while True:
        await asyncio.sleep(0.5)
        try:
            st.eng.tick()
            w = st.eng.want()
            if w:
                what, reason = w
                log.info("engine wants %s: %s", what, reason)
                await execute(st, what, E.AUTO_RESTART if what == "start" else E.AUTO_STOP)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("control loop")
            await asyncio.sleep(5)


# ---------------------------------------------------------------- Bluetooth

class BleLink:
    def __init__(self, client):
        self.c = client

    async def read_status(self):
        return bytes(await asyncio.wait_for(self.c.read_gatt_char(STATUS), GATT_TIMEOUT_S))

    async def read_altitude(self):
        return bytes(await asyncio.wait_for(self.c.read_gatt_char(ALTITUDE), GATT_TIMEOUT_S))

    async def write_action(self, v: int):
        await asyncio.wait_for(self.c.write_gatt_char(ACTION, bytes([v]), response=True), GATT_TIMEOUT_S)

    async def start_notify(self, cb):
        await self.c.start_notify(STATUS, lambda _c, d: cb(bytes(d)))


async def find_source(st: State):
    addr = PIN_ADDRESS or st.address
    if addr:   # known: connect as soon as it advertises (fast after a reset), no full scan
        dev = await BleakScanner.find_device_by_address(addr, timeout=10)
        if dev or PIN_ADDRESS:
            return dev, None
    found = await BleakScanner.discover(timeout=10, return_adv=True)
    best = None
    for dev, adv in found.values():
        uuids = [u.lower() for u in (adv.service_uuids or [])]
        name = adv.local_name or dev.name or ""
        if SERVICE in uuids or name.startswith("Src"):   # "Src" + 4 hex digits (manual shows Src_XXXX)
            if best is None or adv.rssi > best[1].rssi:
                best = (dev, adv)
    return best if best else (None, None)


class LinkStale(Exception):
    """BlueZ still says connected, but nothing has come from the Source for LINK_STALE_S."""


async def session(st: State, link, gone: asyncio.Event):
    """One connection: subscribe, poll, and expose the link for commands until it drops.

    Raises LinkStale when the link is "connected" but dead: a base can drop the link without
    BlueZ noticing (Device1.Connected stays true, every read fails "Not connected", no
    disconnect callback), which would otherwise leave the page at "Connected, no data".
    """
    st.set("connected")
    st.link = link
    st.eng.on_link(True)
    started = time.time()
    fails = 0
    try:
        try:
            st.altitude_ft = altitude_ft(await link.read_altitude())
        except Exception as e:  # noqa: BLE001
            log.warning("altitude read failed: %s", e)
        await link.start_notify(lambda d: st.record(d, "notify"))
        try:
            st.record(await link.read_status(), "read")
        except Exception:  # noqa: BLE001
            pass
        while not gone.is_set():
            try:
                await asyncio.wait_for(gone.wait(), timeout=POLL_S)
            except asyncio.TimeoutError:
                if not st.op_lock.locked():
                    try:
                        st.record(await link.read_status(), "poll")
                        fails = 0
                    except Exception as e:  # noqa: BLE001
                        fails += 1
                        if fails == 1:
                            log.warning("poll read failed: %s: %s", type(e).__name__, e)
                last = max(started, st.reading["ts"] if st.reading else 0)
                if time.time() - last > LINK_STALE_S:
                    raise LinkStale(f"no data for {time.time() - last:.0f} s "
                                    f"({fails} failed reads) although BlueZ says connected")
    finally:
        st.link = None
        st.eng.on_link(False)


async def reset_adapter():
    """Power the adapter off and on (no sudo: BlueZ D-Bus). Clears a wedged BlueZ device
    when even Device1.Disconnect times out."""
    log.warning("bluetooth: BlueZ would not let go of the Source; power-cycling %s", ADAPTER)
    for on in ("false", "true"):
        try:
            p = await asyncio.create_subprocess_exec(
                "busctl", "set-property", "org.bluez", ADAPTER, "org.bluez.Adapter1", "Powered", "b", on,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            _, err = await asyncio.wait_for(p.communicate(), 20)
            if p.returncode:
                log.error("adapter Powered=%s failed: %s", on, err.decode().strip())
        except (OSError, asyncio.TimeoutError) as e:
            log.error("adapter Powered=%s failed: %s", on, e)
        await asyncio.sleep(3)


async def drop_link(client):
    """Disconnect, and if BlueZ hangs or refuses, reset the adapter so the next connect is clean."""
    try:
        await asyncio.wait_for(client.disconnect(), 15)
        if not client.is_connected:
            return
    except Exception as e:  # noqa: BLE001  includes TimeoutError
        log.warning("bluetooth: disconnect failed: %s: %s", type(e).__name__, e)
    await reset_adapter()


async def ble_loop(st: State):
    misses = 0
    while True:
        try:
            if misses == 0:   # once it is missing, stay "not found" between scans
                st.set("scanning", "Looking for the Source...")
            dev, adv = await find_source(st)
            if dev is None:
                misses += 1
                st.set("not_found", "No Source seen. Is it plugged in (green light on) and "
                                    "within Bluetooth range? A phone connected to it also hides it.")
                await asyncio.sleep(min(2 * misses, 20))
                continue
            misses = 0
            st.name = (adv.local_name if adv else None) or dev.name or st.name or "Source"
            st.address = dev.address
            st.rssi = adv.rssi if adv else st.rssi
            st.set("connecting", f"Connecting to {st.name}...")
            gone = asyncio.Event()
            client = BleakClient(dev, disconnected_callback=lambda _c: gone.set(), timeout=20)
            await client.connect()
            try:
                await session(st, BleLink(client), gone)
                st.set("scanning", "Connection lost; reconnecting...")
            except LinkStale as e:
                log.warning("bluetooth: %s; dropping the link", e)
                st.set("scanning", "No data from the Source; reconnecting...")
            finally:
                await drop_link(client)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            st.set("error", f"{type(e).__name__}: {e}")
            log.warning("bluetooth error: %s", e)
        await asyncio.sleep(1)


# ---------------------------------------------------------------- demo machine

class DemoMachine:
    """Behaves like the unit this was written for: its first few pump kicks reset the base
    (link drops, stopped)."""

    def __init__(self, speed):
        self.speed, self.running, self.secs, self.vac, self.temp = speed, False, 0.0, 0, 71.0
        self.resets = int(os.environ.get("DEMO_RESETS", "4"))
        self.up = True
        self.listeners = []

    def status(self):
        left = max(0, E.CYCLE_MIN - int(self.secs // 60)) if self.running else 0
        t = int(self.temp)
        return bytes([t & 255, t >> 8, left, 0, self.vac, 0, 0, 1 if self.running else 0])

    def step(self, dt_s):
        s = dt_s * self.speed
        if self.running:
            self.secs += s
            if self.secs >= E.CYCLE_MIN * 60:
                self.running = False
            heat = (self.secs // 40) % 2 == 0
            self.temp = min(105, self.temp + 0.4 * s) if heat else max(80, self.temp - 0.25 * s)
            before = self.vac
            self.vac = max(0, self.vac - (1 if int(self.secs) % 30 < s else 0)) if self.vac >= 97 else min(100, self.vac + int(4 * s))
            if before >= 98 and self.vac == 97 and self.resets > 0:      # pump kicks: the base resets
                self.resets -= 1
                self.running, self.up = False, False
                return "reset"
        else:
            self.temp = max(71, self.temp - 0.05 * s)
            self.vac = max(0, self.vac - (1 if int(time.time()) % 20 == 0 else 0))
        return None

    def write(self, v):
        if v == 1 and not self.running:
            self.running, self.secs = True, 0.0
        elif v == 0:
            self.running = False


class DemoLink:
    def __init__(self, m: DemoMachine):
        self.m = m

    async def read_status(self):
        if not self.m.up:
            raise ConnectionError("Not connected")
        return self.m.status()

    async def read_altitude(self):
        return bytes([98, 0])

    async def write_action(self, v):
        if not self.m.up:
            raise ConnectionError("Not connected")
        self.m.write(v)

    async def start_notify(self, cb):
        self.m.listeners = [cb]


async def demo_loop(st: State):
    m = DemoMachine(float(os.environ.get("DEMO_SPEED", "1")))
    st.name, st.address, st.rssi = "Src_DEMO", "00:00:00:00:00:00", -60
    while True:
        m.up = True
        gone = asyncio.Event()
        task = asyncio.create_task(session(st, DemoLink(m), gone))
        while True:
            await asyncio.sleep(1)
            if m.step(1) == "reset":
                gone.set()
                break
            for cb in m.listeners:
                cb(m.status())
        await task
        st.set("scanning", "Connection lost; reconnecting...")
        await asyncio.sleep(6)        # the base reboots and advertises again


# ---------------------------------------------------------------- web

class PinGate:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text(f"{secrets.randbelow(10**4):04d}\n")
            path.chmod(0o600)
            log.info("new control PIN written to %s", path)
        self.pin = path.read_text().strip()
        self.fails, self.locked_until = 0, 0.0

    def check(self, given) -> str | None:
        """None if fine, else the reason it was refused."""
        if time.time() < self.locked_until:
            return f"Too many wrong PINs; try again in {int(self.locked_until - time.time())} s"
        if isinstance(given, str) and hmac.compare_digest(given.strip(), self.pin):
            self.fails = 0
            return None
        self.fails += 1
        if self.fails >= PIN_TRIES:
            self.fails, self.locked_until = 0, time.time() + PIN_LOCK_S
        return "Wrong PIN" if given else "PIN needed"


def same_origin_ok(req) -> bool:
    """Commands only from this server's own page: blocks other sites and DNS rebinding."""
    host = req.host or ""
    name = host.rsplit(":", 1)[0].strip("[]").lower()
    try:
        ipaddress.ip_address(name)
    except ValueError:
        if name not in HOST_NAMES:
            return False
    origin = req.headers.get("Origin")
    if origin and origin not in (f"http://{host}", f"https://{host}"):
        return False
    return req.headers.get("X-Source-Turbo") == "1" and req.content_type == "application/json"


def make_app(st: State) -> web.Application:
    app = web.Application()
    routes = web.RouteTableDef()
    pins = PinGate(STATE_DIR / "pin")

    @routes.get("/")
    async def index(_req):
        return web.FileResponse(HERE / "static" / "index.html", headers={"Cache-Control": "no-cache"})

    @routes.get("/healthz")
    async def healthz(_req):
        return web.Response(text="ok")

    @routes.get("/api/status")
    async def status(_req):
        eng = st.eng
        run = eng.run and {k: eng.run[k] for k in ("start", "by", "max_temp", "sealed")}
        return web.json_response({
            "server_time": time.time(),
            "ble": {"state": st.ble, "message": st.message, "since": st.since,
                    "name": st.name, "address": st.address, "rssi": st.rssi},
            "altitude_ft": st.altitude_ft,
            "reading": st.reading,
            "run": run,
            "batch": eng.batch_view(),
            "busy": st.op_lock.locked(),
            "pending_stop": eng.pending_stop,
            "settings": eng.settings,
            "events": list(eng.events)[-40:],
            "runs": list(eng.runs)[-10:],
            "demo": DEMO,
        })

    @routes.get("/api/history")
    async def history(req):
        try:
            hours = min(float(req.query.get("hours", "3")), HIST_HOURS)
        except ValueError:
            hours = 3
        cutoff = time.time() - hours * 3600
        return web.json_response({
            "fields": ["ts", "temp_f", "time_left_min", "vacuum_pct", "fault", "running"],
            "points": [p for p in st.history if p[0] >= cutoff],
        })

    @routes.post("/api/control")
    async def control(req):
        if not same_origin_ok(req):
            return web.json_response({"ok": False, "message": "Refused: not from this page"}, status=403)
        try:
            body = await req.json()
            action = body["action"]
        except (ValueError, KeyError, TypeError):
            return web.json_response({"ok": False, "message": "Bad request"}, status=400)
        who = f"web page, {req.remote}"
        if action not in ("stop", "batch_end"):
            refused = pins.check(body.get("pin"))
            if refused:
                log.warning("control %s refused for %s: %s", action, req.remote, refused)
                return web.json_response({"ok": False, "message": refused, "pin": True}, status=401)
        eng = st.eng
        try:
            if action in ("start", "stop"):
                ok, msg = await execute(st, action, who)
            elif action == "batch_start":
                ok, msg = True, "Batch started"
                if eng.batch_start(body.get("minutes"), who):
                    ok, msg = await execute(st, "start", who)
            elif action == "batch_continue":
                ok, msg = True, "Batch continued"
                if eng.batch_continue(who):
                    ok, msg = await execute(st, "start", who)
            elif action == "batch_end":
                eng.batch_end(who)
                ok, msg = True, "Batch ended; the machine was left as it is"
            elif action == "settings":
                eng.update_settings(body.get("settings") or {}, who)
                ok, msg = True, "Saved"
            else:
                return web.json_response({"ok": False, "message": "Unknown action"}, status=400)
        except ValueError as e:
            return web.json_response({"ok": False, "message": str(e)}, status=400)
        return web.json_response({"ok": ok, "message": msg})

    @routes.get("/logs")
    async def logs(_req):
        files = sorted(DATA_DIR.glob("source-*.csv"), reverse=True) if DATA_DIR.exists() else []
        return web.json_response([{"name": f.name, "bytes": f.stat().st_size} for f in files])

    @routes.get("/logs/{name}")
    async def log_file(req):
        name = req.match_info["name"]
        if not re.fullmatch(r"source-\d{4}-\d{2}-\d{2}\.csv", name):
            raise web.HTTPNotFound()
        f = DATA_DIR / name
        if not f.exists():
            raise web.HTTPNotFound()
        return web.FileResponse(f, headers={"Content-Type": "text/csv",
                                            "Content-Disposition": f'attachment; filename="{name}"'})

    app.add_routes(routes)

    async def start_tasks(app):
        app["ble"] = asyncio.create_task((demo_loop if DEMO else ble_loop)(st))
        app["control"] = asyncio.create_task(control_loop(st))

    async def stop_tasks(app):
        for k in ("ble", "control"):
            app[k].cancel()

    app.on_startup.append(start_tasks)
    app.on_cleanup.append(stop_tasks)
    return app


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    st = State(E.Engine(STATE_DIR))
    st.load_history()
    web.run_app(make_app(st), host="0.0.0.0", port=PORT, print=None)


if __name__ == "__main__":
    main()
