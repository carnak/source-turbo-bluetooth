# Source Turbo Bluetooth monitor

A web dashboard and controller for the ExtractCraft **Source Turbo** vacuum ethanol
evaporator. It runs on a Raspberry Pi near the machine and talks to it over Bluetooth LE,
the same way the original phone app did. You watch and control it from any phone or
computer with a browser.

The original app is no longer in the app stores, which left the machine's Bluetooth
unused. This project brings that back and adds logging, alerts, safety stops, and
unattended **batches** that run several 120-minute cycles in a row.

> Independent project, not made, endorsed or supported by ExtractCraft. It can start a
> machine that heats ethanol, so read [Safety](#safety) first. Use it at your own risk.

![The dashboard during a run: readings, trend charts, control and batch](docs/dashboard.png)

*Screenshots show readings logged from a real machine, with its Bluetooth name replaced by
`Src_XXXX`, except where noted.*

## What it does

- **Live readings**: temperature, vacuum, minutes left in the 120-minute cycle, and
  running/stopped state, with trend charts from 30 minutes to 24 hours.
- **Start and Stop** from the page. A start over Bluetooth is Normal mode: the original
  app had no Turbo command, so Turbo is still the 3-second button hold on the machine.
- **When a run ends early**, the page keeps showing the minutes that run had left and
  why it ended, instead of the machine's own 0.
- **Alerts**: an in-browser sound and vibration at a temperature you choose, and an
  optional stop at that temperature that the Pi carries out with the page closed.
- **Safety stops on runs the Pi started**: if vacuum is not reached within a minute, or
  is lost during a run, the Pi stops the machine. A fault code from the machine pauses
  a batch.
- **Batches**: a target of total running minutes, e.g. 360, spread over several
  120-minute cycles (see [Batches](#batches)).
- **Logs**: one CSV a day, downloadable from the page; runs and events are kept
  across restarts.

![Stopped, with 22 minutes unfinished and the reason](docs/early-stop.png)

*A run that ended early: the machine reports 0 minutes left from then on; the page keeps
the 22 that were left, and says when and why the run stopped.*

<img src="docs/phone-dark.png" width="320" alt="The dashboard on a phone, in dark mode">

*On a phone, following its dark-mode setting.*

## What you need

- A Raspberry Pi with Bluetooth, within Bluetooth range of the machine. Developed on a
  Pi 5 with Raspberry Pi OS (Debian 13); any Linux with BlueZ and Python 3.10+ should do.
- A computer with SSH key login to the Pi, to install from.
- Network access to the Pi from the phone or computer you watch on.

## Install

From a copy of this repository on your computer:

```bash
SOURCE_TURBO_HOST=pi@raspberrypi.local bash deploy.sh
```

It copies the files to `~/source-turbo/` on the Pi, installs [uv](https://docs.astral.sh/uv/)
and the two Python dependencies (`bleak`, `aiohttp`) in a virtual environment there, and
runs the server as a systemd **user** unit that starts at boot, so no `sudo` is needed.
Re-running it, for example to update, is safe even during a run. Then open
`http://<pi-address>:8080/`.

The server finds the Source by its advertised service and reconnects whenever the link
drops. If more than one Source is in range, pin one with `SOURCE_ADDRESS` in
`source-turbo.service`.

**Start, batch start/continue and settings ask for a 4-digit PIN**, made on first start.
Read it on the Pi with `cat ~/source-turbo/state/pin`; the browser remembers it.

## Batches

A batch is a number of running minutes to reach, e.g. 360.

![A batch in progress: 30 of 360 minutes, 2 restarts](docs/batch-demo.png)

*From the demo mode, not a real machine: the simulated base reset twice and the batch
restarted it both times.*

While a batch is open:

- **Fault stop** (the machine stopped as the Bluetooth link dropped, and came back on
  Bluetooth within 3 minutes): wait 5 s, send start, check it took. Up to 40 restarts per
  batch; 3 starts in a row that do not take pause it. See [The base-reset fault](#the-base-reset-fault).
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

### The base-reset fault

The machine this was written for had a base that sometimes reset itself mid-run, as the
vacuum pump kicked back in. The Bluetooth link dropped at that instant, and when it came
back the machine read stopped, with its timer cleared and no fault code. It happened both
from cold and well into warm runs. A power dip as the pump motor starts would explain it,
but that is a guess from the Bluetooth side. The resets have not come back since that base
was replaced.

Stopping with the machine's button never drops the link, so the Pi can tell the two
apart: a stop **with** a link drop is the fault, and a stop with the link up is a person
at the button. Batches rely on that to restart only the fault.

![Event list showing three base resets, after 112, 78 and 21 minutes](docs/events.png)

*One day's events from that machine, with three resets in the afternoon.*

## Troubleshooting

- **"No Source seen"**: check the machine is plugged in, and that no phone is connected
  to it. The Source takes one Bluetooth client at a time, and a connected phone hides it
  from the Pi.
- **"Connected, no data"**, briefly: a base can drop the link without the Pi's Bluetooth
  stack noticing. After 40 s without a reading the server drops the link, power-cycles
  the Pi's Bluetooth adapter if needed (no `sudo`), and reconnects; the machine keeps
  running meanwhile. If it ever stays stuck, do the same by hand:
  `busctl set-property org.bluez /org/bluez/hci0 org.bluez.Adapter1 Powered b false`,
  then the same with `b true`.
- **The page is slow to answer**: Pi Wi-Fi power saving is often the cause. Turn it off
  with `sudo nmcli connection modify "<Wi-Fi connection name>" 802-11-wireless.powersave 2`
  and reconnect (`nmcli connection show` lists the names).
- **The log**:

  ```bash
  journalctl _SYSTEMD_USER_UNIT=source-turbo.service -n 50   # its log
  systemctl --user restart source-turbo
  ```

  Raspberry Pi OS keeps the journal in memory, so `journalctl --user` usually shows
  nothing; the filter above works for any user in the `adm` group, as the default user is.

## Safety

The Source Turbo heats ethanol under vacuum. This software can start it remotely, and a
batch restarts it after a fault stop without anyone present. Follow the manufacturer's
instructions about supervision and ventilation. The Pi's stops are a convenience, not a
safety device: the machine's own controls and its 120-minute cut-off still apply.

## Security

The page has no login, so keep the Pi on a trusted network, not exposed to the internet.

- Start, batch start/continue and settings need the PIN. Five wrong tries lock it for
  5 minutes. **Stop and End batch need no PIN**, so anyone on the page can always stop
  the machine.
- Commands are accepted only from the page itself: a custom header, a JSON body, a
  matching `Origin`, and a `Host` that is an IP address, `localhost`, or the Pi's own
  name (`<hostname>`, `<hostname>.local`). Add other names in `HOST_NAMES`. This stops
  other web sites, and DNS rebinding, from sending commands through your browser.

## The protocol

Worked out from the original Android app (`com.newsource.newsource.app` 1.1.0). The
Source advertises one service. All its characteristics share the base UUID
`b21f585d-2b94-4c17-89ef-ad65d1dfff..` and differ in the last byte:

| Last byte | Use |
|---|---|
| `00` | service, advertised. Device name `Src` + four hex digits (`Src_XXXX` in the manual) |
| `06` status, notify + read | 16-bit little-endian temperature °F, minutes left, vacuum %, then a fault byte and an action byte (0 = stopped) |
| `03` read | altitude setting: 97 = sea level ... 105 = 8,000 ft |
| `04` read/write | reads `120`, apparently the cut-off in minutes; never written here |
| `05` read/write | action: reads 1 while running; write 1 = start (Normal mode), 0 = stop, as the app did |
| `01 02 07 08 09` | recipe, mode, cycles, rname, device_name: read back empty or zero, unused by the app |

Worth knowing:

- The temperature is the base's own estimate, not a probe in the liquid. While ethanol
  boils off it swings between about 80 and 106 °F as the heater cycles, and it climbs
  once the ethanol is gone.
- The machine reports 0 minutes left whenever it is stopped, however it stopped.

`monitor.py` is a small read-only client for a laptop in range, handy for checking a
machine before installing the Pi: `uv run monitor.py [--alert 115] [--dump]`.

## Development

Try it without a machine: a simulated Source that resets on its first four pump kicks.

```bash
DEMO=1 DEMO_SPEED=30 DATA_DIR=/tmp/st/logs STATE_DIR=/tmp/st/state PORT=8099 \
  uv run --with bleak --with aiohttp python server.py
```

Then open `http://localhost:8099/`. `DEMO_SPEED` runs it that many times faster.

Tests: `test_engine.py` replays the batch and safety cases on a fake clock, and
`test_server.py` checks that a dead Bluetooth link is dropped and a live one kept.

```bash
uv run --with pytest --with bleak --with aiohttp pytest -q test_engine.py test_server.py
```

| File | What it is |
|---|---|
| `server.py` | Bluetooth link, web server and API, demo machine |
| `engine.py` | runs, batches, alerts and auto-stops; no Bluetooth, so it is testable |
| `static/index.html` | the dashboard, one file, no build step |
| `monitor.py` | read-only terminal monitor |
| `deploy.sh`, `source-turbo.service` | install on the Pi |
| `test_engine.py`, `test_server.py` | tests |
| `docs/` | the screenshots in this README |

API: `GET /api/status`, `GET /api/history?hours=N`, `POST /api/control`, `GET /logs`,
`GET /healthz`. `server.py` documents each.

Issues and pull requests are welcome. It has been tested on one machine only, so reports
from other units, especially other firmware or app versions, are the most useful.

## License

MIT. See `LICENSE`.
