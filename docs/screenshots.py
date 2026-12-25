# /// script
# requires-python = ">=3.10"
# dependencies = ["aiohttp>=3.9", "bleak>=0.22", "playwright>=1.45", "tzdata"]
# ///
"""Make the README screenshots in dark mode, from a real day's logs but never the live page.

The live page shows client IP addresses in its events and the Source's Bluetooth address
in its footer. So this replays a copy of the Pi's files through a stand-in for the API, as
of a moment you pick, with the Source named Src_XXXX, no address or altitude, and "web page,
<ip>" cut to "web page". The batch picture comes from the demo machine (server.py DEMO=1),
because a stand-in batch would be made up.

  scp pi@<pi>:source-turbo/logs/source-YYYY-MM-DD.csv pi@<pi>:source-turbo/state/events.jsonl \\
      pi@<pi>:source-turbo/state/runs.jsonl /tmp/st/
  uv run playwright install chromium          # once
  uv run docs/screenshots.py --dir /tmp/st --day 2026-12-25 --at 16:50 --since 14:27

--since drops everything earlier (e.g. before a part was swapped); --skip-events leaves out
events by their seq number. Writes docs/dashboard.png, phone-dark.png, events.png and
batch-demo.png.
"""

import argparse
import asyncio
import csv
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp import web
from playwright.async_api import async_playwright

REPO = Path(__file__).resolve().parent.parent
DOCS = REPO / "docs"
NAME = "Src_XXXX"


def clean(text: str) -> str:
    return re.sub(r"web page, [^)]*", "web page", text)


def load(args):
    tz = ZoneInfo(args.tz)
    day = dt.date.fromisoformat(args.day)
    at_t = lambda hhmm: dt.datetime.combine(day, dt.time.fromisoformat(hhmm), tz).timestamp()
    since, at = at_t(args.since), at_t(args.at)
    src = Path(args.dir)
    points = []
    with open(src / f"source-{args.day}.csv", newline="") as fh:
        for row in csv.DictReader(fh):
            ts = dt.datetime.fromisoformat(row["time"]).replace(tzinfo=tz).timestamp()
            if since <= ts <= at:
                points.append([ts, int(row["temp_f"]), int(row["time_left_min"]), int(row["vacuum_pct"]),
                               int(row["fault"]), int(row["running"])])
    if not points:
        sys.exit("no readings between --since and --at")
    skip = {int(s) for s in args.skip_events.split(",") if s}
    events = []
    for line in open(src / "events.jsonl"):
        e = json.loads(line)
        if since <= e["ts"] <= at and e["seq"] not in skip:
            events.append(dict(e, text=clean(e["text"])))
    runs = []
    for line in open(src / "runs.jsonl"):
        r = json.loads(line)
        if r["start"] >= since and r["end"] <= at:
            runs.append(dict(r, by=clean(r["by"])))
    p = points[-1]
    reading = {"temp_f": p[1], "time_left_min": p[2], "vacuum_pct": p[3], "fault": p[4],
               "running": bool(p[5]), "raw": "", "ts": p[0]}
    run = None
    if reading["running"]:
        starts = [e for e in events if e["kind"] == "start"]
        begun = starts[-1]["ts"] if starts else p[0] - (120 - p[2]) * 60
        run = {"start": begun, "by": "button", "sealed": True,
               "max_temp": max(q[1] for q in points if q[0] >= begun)}
    status = {
        "server_time": p[0] + 6,
        "ble": {"state": "connected", "message": "", "since": since, "name": NAME, "address": None, "rssi": None},
        "altitude_ft": None, "reading": reading, "run": run, "batch": None, "busy": False,
        "pending_stop": None, "settings": {"temp_on": False, "temp_f": 110},
        "events": events[-40:], "runs": runs[-10:], "demo": False,
    }
    return status, points


async def replay_server(status, points, port):
    app = web.Application()

    async def index(_r):
        return web.FileResponse(REPO / "static" / "index.html")

    async def api_status(_r):
        return web.json_response(status)

    async def history(r):
        hours = min(float(r.query.get("hours", "2")), 24)
        cut = status["server_time"] - hours * 3600
        return web.json_response({"fields": ["ts", "temp_f", "time_left_min", "vacuum_pct", "fault", "running"],
                                  "points": [q for q in points if q[0] >= cut]})

    async def logs(_r):
        return web.json_response([])

    app.add_routes([web.get("/", index), web.get("/api/status", api_status),
                    web.get("/api/history", history), web.get("/logs", logs)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return runner


def start_demo(port, state):
    env = dict(os.environ, DEMO="1", DEMO_SPEED="60", DEMO_RESETS="0", PORT=str(port),
               DATA_DIR=str(state / "logs"), STATE_DIR=str(state / "state"))
    proc = subprocess.Popen([sys.executable, str(REPO / "server.py")], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(60):
        try:
            urllib.request.urlopen(base + "/healthz", timeout=1)
            break
        except OSError:
            time.sleep(0.5)
    else:
        proc.kill()
        sys.exit("the demo server did not start")
    time.sleep(3)   # let the demo machine connect
    pin = (state / "state" / "pin").read_text().strip()
    req = urllib.request.Request(base + "/api/control", method="POST",
                                 data=json.dumps({"action": "batch_start", "minutes": 360, "pin": pin}).encode(),
                                 headers={"Content-Type": "application/json", "X-Source-Turbo": "1"})
    print("demo batch:", json.load(urllib.request.urlopen(req, timeout=20))["message"])
    return proc, base


async def settle(page):
    await page.wait_for_function("document.querySelector('#chartTemp path') !== null", timeout=15000)
    await page.wait_for_timeout(1500)


async def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", required=True, help="folder with the day's CSV, events.jsonl, runs.jsonl")
    ap.add_argument("--day", required=True, help="YYYY-MM-DD")
    ap.add_argument("--at", required=True, help="HH:MM, the moment the pictures show")
    ap.add_argument("--since", default="00:00", help="HH:MM, ignore everything earlier")
    ap.add_argument("--skip-events", default="", help="comma-separated event seq numbers to leave out")
    ap.add_argument("--tz", default="America/New_York", help="the Pi's time zone")
    ap.add_argument("--no-batch", action="store_true", help="skip the demo batch picture")
    args = ap.parse_args()

    status, points = load(args)
    runner = await replay_server(status, points, 8098)
    demo = None
    tmp = tempfile.TemporaryDirectory()
    if not args.no_batch:
        demo = start_demo(8099, Path(tmp.name))
    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            ctx = dict(color_scheme="dark", timezone_id=args.tz, locale="en-US", device_scale_factor=2)

            desk = await browser.new_page(viewport={"width": 960, "height": 1100}, **ctx)
            await desk.goto("http://127.0.0.1:8098/")
            await settle(desk)
            bottom = await desk.evaluate(
                "document.querySelector('section[aria-label=\"Batch\"]').getBoundingClientRect().bottom + 8")
            await desk.screenshot(path=DOCS / "dashboard.png", full_page=True,
                                  clip={"x": 0, "y": 0, "width": 960, "height": bottom})
            await desk.locator("section:has(#events)").screenshot(path=DOCS / "events.png")

            phone = await browser.new_page(viewport={"width": 390, "height": 1050}, is_mobile=True,
                                           has_touch=True, **ctx)
            await phone.goto("http://127.0.0.1:8098/")
            await settle(phone)
            await phone.screenshot(path=DOCS / "phone-dark.png")

            if demo:
                page = await browser.new_page(viewport={"width": 960, "height": 1100}, **ctx)
                await page.goto(demo[1] + "/")
                await page.wait_for_function(
                    "(() => { const t = document.getElementById('batchNums').textContent;"
                    " return /^\\d+/.test(t) && parseInt(t) >= 30; })()", timeout=120000)
                await page.wait_for_timeout(500)
                await page.locator('section[aria-label="Batch"]').screenshot(path=DOCS / "batch-demo.png")
            await browser.close()
    finally:
        await runner.cleanup()
        if demo:
            demo[0].terminate()
            demo[0].wait(10)
        tmp.cleanup()
    print("wrote", ", ".join(p.name for p in sorted(DOCS.glob("*.png"))))


if __name__ == "__main__":
    asyncio.run(main())
