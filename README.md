# Source Turbo Bluetooth monitor

A web dashboard and controller for the ExtractCraft **Source Turbo** vacuum ethanol
evaporator. It runs on a Raspberry Pi near the machine and talks to it over Bluetooth LE,
the same way the original phone app did.

It exists because that app is no longer in the App Store, which left the machine's
Bluetooth unused. This project brings that back on any phone or computer with a browser,
and adds logging, alerts, and unattended **batches** that work around a reset fault
seen on one unit (described below).

> This is an independent owner project. It is not made, endorsed or supported by
> ExtractCraft. It is shared so the vendor can see what was done and other owners can
> use it, at their own risk.

![The dashboard during a run: readings, trend charts, control and batch](docs/dashboard.png)

*The dashboard during a run. Except where noted, the screenshots show readings logged from
a real machine, with its Bluetooth name replaced by `Src_XXXX`.*

## What it does

- **Live readings**: temperature, vacuum, minutes left in the 120-minute cycle, and
  running/stopped state, with trend charts from 30 minutes to 24 hours.
- **Start and Stop** from the page. A start over Bluetooth is Normal mode: the app had
  no Turbo command, so Turbo is still the 3-second button hold on the machine.
- **When a run ends early**, the page keeps showing the minutes that run had left and
  why it ended, instead of the machine's own 0.
- **Alerts**: an in-browser sound and vibration at a temperature you choose, and an
  optional stop at that temperature that the Pi carries out with the page closed.
- **Safety stops on runs the Pi started**: if vacuum is not reached within a minute, or
  is lost during a run, the Pi stops the machine. A fault code from the machine pauses
  a batch.
- **Batches**: a target of total running minutes, e.g. 360, spread over several
  120-minute cycles (see below).
- **Logs**: one CSV a day, downloadable from the page; runs and events are kept
  across restarts.

### A run that ended early

![Stopped, with 22 minutes unfinished and the reason](docs/early-stop.png)

The machine reset itself with 22 minutes to go. It reports 0 minutes left from then on; the
page keeps the 22, and says when and why the run stopped.

### On a phone

<img src="docs/phone-dark.png" width="320" alt="The dashboard on a phone, in dark mode">

The page follows the phone's light or dark setting.

## The protocol

The Source advertises one service. All its characteristics share the base UUID
`b21f585d-2b94-4c17-89ef-ad65d1dfff..`, and differ in the last byte:

| Last byte | Use |
|---|---|
| `00` | service, advertised. Device name `Src` + four hex digits (`Src_XXXX` in the manual) |
| `06` status, notify + read | 16-bit little-endian temperature °F, minutes left, vacuum %, then a fault byte and an action byte (0 = stopped) |
| `03` read | altitude setting: 97 = sea level ... 105 = 8,000 ft |
| `04` read/write | reads `120`, apparently the cut-off in minutes; never written here |
| `05` read/write | action: reads 1 while running; write 1 = start (Normal mode), 0 = stop, as the app did |
| `01 02 07 08 09` | recipe, mode, cycles, rname, device_name: read back empty or zero, unused by the app |

This was learned from the vendor's Android app (`com.newsource.newsource.app` 1.1.0).
A few things worth knowing:

- The temperature is the base's own estimate, not a probe in the liquid. While ethanol
  boils off it swings between about 80 and 106 °F as the heater cycles, and it climbs
  once the ethanol is gone.
- The machine reports 0 minutes left whenever it is stopped, however it stopped.
- Only one Bluetooth client at a time: a phone connected to the Source hides it from
  the Pi.

## Observed on one unit: the base-reset fault

On the unit this was written for, logged on seven days from 29 November to 13 December
2026, the base sometimes resets itself in the middle of a run:

- It happens as the vacuum pump kicks back in, with vacuum down to about 97-98 % (13 of
  15 times; the other two came seconds after a restart, at 91-94 %). The Bluetooth link
  drops at that instant. When it comes back, 18 to 93 seconds after the last good reading,
  the machine reads stopped with its timer cleared and **no fault code**.
- 15 such stops were logged. Seven came within two minutes of starting a cold machine. The
  other eight came with the base warm, at its 105 °F working temperature, between 2 and
  112 minutes into a run. So it is not only a cold-start problem.
- Some pump kicks drop only the Bluetooth link while the machine keeps running (six in
  the first nine minutes of one run).
- Stopping with the machine's button never dropped the link.

A power dip that resets the base's controller as the pump motor starts would explain all
of this, but that is a guess from the Bluetooth side: nothing was measured inside the
machine.

One day's event list, with three resets in the afternoon:

![Event list showing three base resets, after 112, 78 and 21 minutes](docs/events.png)

Because the link drops, the Pi can tell the two kinds of stop apart: a stop **with** a
link drop is the fault, and a stop with the link up is a person at the button. The batch
logic relies on that.

## Batches

A batch is a number of running minutes to reach, e.g. 360.

![A batch in progress: 30 of 360 minutes, 2 restarts](docs/batch-demo.png)

*From the demo mode below, not a real machine: the simulated base reset twice and the batch
restarted it both times.*

While a batch is open:

- **Fault stop** (stopped with a link drop, and back on Bluetooth within 3 minutes):
  wait 5 s, send start, check it took. Up to 40 restarts per batch; 3 starts in a row
  that do not take pause it.
- **Button stop**: the batch pauses. The button, e.g. a 3-second hold for Turbo, also
  continues a paused batch.
- **120-minute cut-off**: the batch waits for **Continue** on the page or the button.
- A start the Pi sent that has not reached 50 % vacuum after 60 s, or that loses
  vacuum, is stopped.
- The optional temperature limit stops the machine and pauses the batch; a fault code
  from the machine pauses it.
- **Target reached**: the machine is stopped and the batch is complete.

Only minutes the machine actually ran count. Restarts are always Normal mode. If the Pi
is unsure what happened, because it lost contact or restarted itself, it does not
restart the machine.

## Hardware

- A Raspberry Pi with Bluetooth, within Bluetooth range of the machine. Written on a
  Pi 5 with Raspberry Pi OS (Debian 13); any Linux with BlueZ and Python 3.10+ should do.
- Network access to the Pi from the phone or computer you watch on.

## Install

On your computer, with SSH key login to the Pi:

```bash
SOURCE_TURBO_HOST=pi@raspberrypi.local bash deploy.sh
```

It copies the files to `~/source-turbo/` on the Pi, installs [uv](https://docs.astral.sh/uv/)
and the two Python dependencies (`bleak`, `aiohttp`) in a virtual environment there, and
runs the server as a systemd **user** unit, so no `sudo` is needed. Re-running it is safe,
also during a run. Then open `http://<pi-address>:8080/`.

The server finds the Source by its advertised service and reconnects whenever the link
drops. If more than one Source is in range, pin one with `SOURCE_ADDRESS` in
`source-turbo.service`.

A base can also drop the link without BlueZ noticing: it still says connected, every
read fails "Not connected", and even a disconnect times out, so the page would sit at
"Connected, no data". The server treats 40 s without a reading as a dead link. It drops
the link, power-cycles the Pi's Bluetooth adapter if BlueZ will not let go (over D-Bus,
no `sudo`), and reconnects. The machine keeps running meanwhile. To do the same by hand:
`busctl set-property org.bluez /org/bluez/hci0 org.bluez.Adapter1 Powered b false`, then
`b true`.

Useful on the Pi:

```bash
journalctl --user -u source-turbo -n 30      # its log
systemctl --user restart source-turbo
cat ~/source-turbo/state/pin                 # the control PIN
```

Pi Wi-Fi power saving can make the page slow to answer; turning it off for the Wi-Fi
connection with `nmcli` helps.

## Security

The page has no login, so keep the Pi on a trusted network.

- **Start, batch start/continue and settings need a 4-digit PIN.** It is made on first
  start in `~/source-turbo/state/pin`, and the browser remembers it. Five wrong tries
  lock it for 5 minutes. **Stop and End batch need no PIN**, so anyone on the page can
  always stop the machine.
- Commands are accepted only from the page itself: a custom header, a JSON body, a
  matching `Origin`, and a `Host` that is an IP address, `localhost`, or the Pi's own
  name (`<hostname>`, `<hostname>.local`). Add other names in `HOST_NAMES`. This stops
  other web sites, and DNS rebinding, from sending commands through your browser.

## Try it without a machine

A simulated Source that resets on its first four pump kicks, like the unit above:

```bash
DEMO=1 DEMO_SPEED=30 DATA_DIR=/tmp/st/logs STATE_DIR=/tmp/st/state PORT=8099 \
  uv run --with bleak --with aiohttp python server.py
```

Then open `http://localhost:8099/`. `DEMO_SPEED` runs it that many times faster.

## Tests

`test_engine.py` replays the batch and safety cases on a fake clock, and `test_server.py`
checks that a dead link is dropped and a live one kept:

```bash
uv run --with pytest --with bleak --with aiohttp pytest -q test_engine.py test_server.py
```

## Files

| File | What it is |
|---|---|
| `server.py` | Bluetooth link, web server and API, demo machine |
| `engine.py` | runs, batches, alerts and auto-stops; no Bluetooth, so it is testable |
| `static/index.html` | the dashboard, one file, no build step |
| `monitor.py` | read-only terminal monitor for a laptop in range: `uv run monitor.py [--alert 115] [--dump]` |
| `deploy.sh`, `source-turbo.service` | install on the Pi |
| `test_engine.py`, `test_server.py` | tests |
| `docs/` | the screenshots in this README |

API: `GET /api/status`, `GET /api/history?hours=N`, `POST /api/control`, `GET /logs`,
`GET /healthz`. `server.py` documents each.

## Safety

The Source Turbo heats ethanol under vacuum. This software can start it remotely, and a
batch restarts it after a fault stop without anyone present. Follow the manufacturer's
instructions about supervision and ventilation. The Pi's stops are a convenience, not a
safety device: the machine's own controls and its 120-minute cut-off still apply.

## License

MIT. See `LICENSE`.
