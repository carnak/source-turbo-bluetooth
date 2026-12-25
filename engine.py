"""Runs, batches, alerts and auto-stop for the Source Turbo. No Bluetooth in here: server.py
feeds it readings and link changes and asks want() what to send, so it runs on a fake clock
in tests.

What logs from a machine with the base-reset fault showed, which the rules below rely on:
- The base sometimes died the moment the pump kicked in (vacuum back down at 97-98 %), most
  often in the first minutes from cold, but also warm and well into a run.
  The Bluetooth link dropped at that instant and, on reconnect, the machine read stopped with
  the 120-min timer cleared. A power dip resetting the base is the likely cause.
- Pressing the button to stop never dropped the link.
- Some pump kicks drop only the link while the machine keeps running.
So in a batch, a stop is a malfunction (restart it) only if the link dropped around it.

A batch is a target of total running minutes over several 120-min cycles. It restarts
malfunctions by itself; at the 120-min cut-off it waits for Continue (or the button).
"""

import collections
import json
import logging
import os
import time
from pathlib import Path

log = logging.getLogger("source-turbo")

CYCLE_MIN = 120          # the machine's own cut-off
AUTO_RESTART, AUTO_STOP = "auto-restart", "auto-stop"   # "who" for the commands the engine asks for
SEAL_S, SEAL_PCT = 60, 50        # a start we sent has not sealed: under 50 % this long after it
LEAK_S, LEAK_PCT = 60, 80        # seal lost: under this much for this long, once it had sealed
TEMP_HOLD_S = 5                  # temperature limit must hold this long (ignores one odd packet)
LOW_TIME_MIN = 10
LOST_S = 120                     # warn when a running machine has been out of contact this long
CMD_WINDOW_S = 30                # a start/stop seen this soon after our command is ours
DROP_BEFORE_S = 10               # link dropped at most this long after a stop: still a malfunction
RECONNECT_S = 180                # a malfunction only if the link came back within this
SETTLE_S = 5                     # wait after a malfunction before restarting
MAX_RESTARTS = 40
MAX_FAILS = 3                    # start commands in a row that did not take
SAME_RUN_S = 240
STALE_S = 30

DEFAULTS = {"temp_on": False, "temp_f": 110}   # stop the machine at this temperature


def clean_settings(new: dict, old: dict) -> dict:
    s = dict(old)
    for k, v in new.items():
        if k == "temp_on":
            if not isinstance(v, bool):
                raise ValueError("temp_on must be true or false")
        elif k == "temp_f":
            if isinstance(v, bool) or not isinstance(v, int) or not 80 <= v <= 250:
                raise ValueError("temp_f must be a whole number from 80 to 250")
        else:
            raise ValueError(f"unknown setting {k}")
        s[k] = v
    return s


class Engine:
    def __init__(self, data_dir: Path, clock=time.time):
        self.dir, self.clock = data_dir, clock
        self.dir.mkdir(parents=True, exist_ok=True)
        self.events = collections.deque(self._tail("events.jsonl", 300), maxlen=300)
        self.runs = collections.deque(self._tail("runs.jsonl", 200), maxlen=200)
        self.seq = max((e.get("seq", 0) for e in self.events), default=0)
        saved = self._load("state.json")
        self.run = saved.get("run") if isinstance(saved.get("run"), dict) else None
        self.batch = saved.get("batch") if isinstance(saved.get("batch"), dict) else None
        try:
            self.settings = clean_settings(saved.get("settings") or {}, DEFAULTS)
        except (ValueError, AttributeError):
            self.settings = dict(DEFAULTS)
        self.prev = None              # last reading (this process)
        self.link = False
        self.drop_ts = None           # when the link last dropped
        self.cmd = None               # (time, "start"|"stop", who)
        self.busy = False             # a command is being carried out
        self.pending_stop = None      # reason; sticky until the machine reads stopped
        self.stop_seen = None         # (time, run end reason) while waiting to see if the link drops
        self._stop_batch_as = None
        self._hot_since = self._low_since = None
        if self.batch and self.batch["status"] == "active":
            self.batch["restart_at"] = None   # decide again from what the machine says now

    # ------------------------------------------------------------ storage
    def _load(self, name):
        try:
            d = json.loads((self.dir / name).read_text())
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _tail(self, name, n):
        try:
            lines = (self.dir / name).read_text().splitlines()[-n:]
        except OSError:
            return []
        out = []
        for ln in lines:
            try:
                out.append(json.loads(ln))
            except ValueError:      # a line cut short by a power loss
                pass
        return out

    def _append(self, name, obj):
        try:
            with (self.dir / name).open("a") as fh:
                fh.write(json.dumps(obj) + "\n")
        except OSError as e:        # a full card must not stop the rules
            log.error("cannot write %s: %s", name, e)

    def save(self):
        tmp = self.dir / "state.json.tmp"
        try:
            tmp.write_text(json.dumps({"run": self.run, "batch": self.batch, "settings": self.settings}))
            os.replace(tmp, self.dir / "state.json")
        except OSError as e:
            log.error("cannot save state: %s", e)

    def event(self, kind, text, level="info"):
        self.seq += 1
        e = {"seq": self.seq, "ts": self.clock(), "kind": kind, "level": level, "text": text}
        self.events.append(e)
        self._append("events.jsonl", e)
        log.info("event [%s] %s", level, text)

    # ------------------------------------------------------------ what the page shows
    def batch_view(self):
        b = self.batch
        if not b:
            return None
        v = {k: b[k] for k in ("target_min", "status", "note", "restarts", "started", "ended")}
        v["done_min"] = self.batch_done()
        v["restart_in"] = max(0, round(b["restart_at"] - self.clock())) if b.get("restart_at") else None
        return v

    def batch_done(self):
        b = self.batch
        if not b:
            return 0
        cur = CYCLE_MIN - self.run["left"] if self.run and b["status"] == "active" else 0
        return b["done_min"] + cur

    # ------------------------------------------------------------ batch commands (from the page)
    def batch_start(self, minutes, who):
        if self.batch and self.batch["status"] in ("active", "waiting", "paused"):
            raise ValueError("A batch is already open; end it first")
        if isinstance(minutes, bool) or not isinstance(minutes, int) or not 10 <= minutes <= 12 * 60:
            raise ValueError("Batch length must be 10 to 720 minutes")
        running = bool(self.run)
        self.batch = {"target_min": minutes, "status": "active" if running else "paused",
                      "note": "Starting the machine" if not running else "", "done_min": 0,
                      "restarts": 0, "fails": 0, "restart_at": None, "started": self.clock(), "ended": None}
        self.event("batch", f"Batch of {minutes} min started ({who})"
                   + (f"; the current run ({CYCLE_MIN - self.run['left']} min so far) counts" if running else ""))
        self.save()
        return not running          # the caller starts the machine

    def batch_continue(self, who):
        b = self.batch
        if not b or b["status"] not in ("waiting", "paused"):
            raise ValueError("No waiting or paused batch")
        b["fails"] = 0
        self.event("batch", f"Batch continued ({who})")
        self.save()
        return not self.run         # the caller starts the machine if it is stopped

    def batch_end(self, who, status="ended", note=""):
        b = self.batch
        if not b or b["status"] in ("ended", "complete"):
            return
        b.update(status=status, note=note or f"Ended ({who})", restart_at=None, ended=self.clock())
        self.event("batch", f"Batch {status} after {self.batch_done()} of {b['target_min']} min, "
                            f"{b['restarts']} restarts. {b['note']}", "info" if status == "complete" else "warn")
        self.save()

    def _pause(self, note, level="crit"):
        b = self.batch
        if b and b["status"] == "active":
            b.update(status="paused", note=note, restart_at=None)
            self.event("batch", f"Batch paused: {note}", level)
            self.save()

    def update_settings(self, new: dict, who: str):
        s = clean_settings(new, self.settings)
        changed = [k for k in s if s[k] != self.settings[k]]
        self.settings = s
        if changed:
            self.event("settings", "Auto-stop: " + (f"stop at {s['temp_f']} °F" if s["temp_on"] else "off") + f" ({who})")
        self.save()

    # ------------------------------------------------------------ commands (server.py carries them out)
    def want(self):
        """("stop"|"start", reason) for the server to send now, or None."""
        if self.busy or not self.link or not self.prev or self.clock() - self.prev["ts"] > STALE_S:
            return None
        if self.pending_stop and self.prev["running"]:
            return "stop", self.pending_stop
        b = self.batch
        if (b and b["status"] == "active" and b.get("restart_at") and self.clock() >= b["restart_at"]
                and not self.prev["running"] and self.stop_seen is None):
            return "start", f"restart {b['restarts'] + 1} after a malfunction"
        return None

    def note_command(self, what, who):
        self.cmd = (self.clock(), what, who)
        self.busy = True

    def command_done(self, what, who, ok, msg=""):
        """After the server sent a command and checked the machine's answer."""
        self.busy = False
        if ok:
            return
        self.cmd = None
        b = self.batch
        if what == "start" and who == AUTO_RESTART and b and b["status"] == "active":
            b["fails"] += 1
            self.event("command", f"Restart did not take ({msg})", "warn")
            if b["fails"] >= MAX_FAILS:
                self._pause(f"{MAX_FAILS} restarts in a row did not take")
            else:
                b["restart_at"] = self.clock() + SETTLE_S
            self.save()
            return
        self.event("command", f"{what.title()} command failed: {msg}", "warn")
        if what == "start" and b and b["status"] == "paused":
            b["note"] = f"Start failed: {msg}"
            self.save()

    def _ours(self, what):
        c = self.cmd
        return c if c and c[1] == what and self.clock() - c[0] <= CMD_WINDOW_S else None

    # ------------------------------------------------------------ link and readings
    def on_link(self, up):
        now = self.clock()
        if up == self.link:
            return
        self.link = up
        if not up:
            self.drop_ts = now
            # A stop seen just before the link dropped: the base reset (malfunction).
            if self.stop_seen and now - self.stop_seen[0] <= DROP_BEFORE_S:
                self._malfunction(now)

    def on_reading(self, r):
        now = self.clock()
        if r["running"]:
            est = now - (CYCLE_MIN - r["time_left_min"]) * 60
            if self.run and now - self.run["last"] > LOST_S and abs(est - self.run["start"]) > SAME_RUN_S:
                self._end(now, "Ended while the Pi was not connected", self.run["last"])
            if self.run is None:
                self._begin(now, est, r)
            self._during(now, r)
        elif self.run:
            self._stopped(now, r)
        else:
            self.pending_stop = None
        if r["fault"] and (self.prev is None or r["fault"] != self.prev["fault"]):
            self.event("fault", f"The machine reports fault code {r['fault']}", "crit")
            self._pause(f"fault code {r['fault']}")
        self.prev = r

    def _begin(self, now, est, r):
        c = self._ours("start")
        fresh = r["time_left_min"] >= CYCLE_MIN - 1
        by = c[2] if c else ("button" if fresh else "unknown")
        self.run = {"start": now if (c or fresh) else est, "by": by, "max_temp": r["temp_f"],
                    "sealed": r["vacuum_pct"] >= 95, "warned": [], "last": now, "left": r["time_left_min"]}
        self._hot_since = self._low_since = None
        self.pending_stop, self.stop_seen = None, None
        if c:
            self.event("start", f"Started in Normal mode ({c[2]})")
        elif fresh:
            self.event("start", "Started at the machine")
        else:
            self.event("start", f"Run in progress, {r['time_left_min']} min left")
        b = self.batch
        if b and b["status"] in ("waiting", "paused"):
            first = b["note"] == "Starting the machine"
            b.update(status="active", note="", restart_at=None)
            if not first:
                self.event("batch", "Batch running again")
        if b and b["status"] == "active":
            b["restart_at"] = None
            if c and c[2] == AUTO_RESTART:
                b["restarts"] += 1
                b["fails"] = 0
        self.save()

    def _warn(self, key, text, level="warn", kind=None):
        if key not in self.run["warned"]:
            self.run["warned"].append(key)
            self.event(kind or key, text, level)
            self.save()

    def _during(self, now, r):
        run, s, b = self.run, self.settings, self.batch
        if now - run["last"] > LEAK_S:          # readings paused: hold-timers start over
            self._hot_since = self._low_since = None
        run["last"], run["left"] = now, r["time_left_min"]
        run["max_temp"] = max(run["max_temp"], r["temp_f"])
        if "lost" in run["warned"]:
            run["warned"].remove("lost")
            self.event("link", "In contact with the Source again; it is still running")
        ours = run["by"] not in ("button", "unknown")

        if r["vacuum_pct"] >= 95 and not run["sealed"]:
            run["sealed"] = True
            self.save()
        if not run["sealed"]:
            if now - run["start"] >= SEAL_S and r["vacuum_pct"] < SEAL_PCT:
                self._warn("noseal", f"Not sealing: vacuum only {r['vacuum_pct']} % after a minute. Press down "
                                     "on the lid; check the relief screw and seals.", "crit")
                if ours:
                    self._request_stop(f"not sealing ({r['vacuum_pct']} % vacuum)")
        elif r["vacuum_pct"] < LEAK_PCT:
            self._low_since = self._low_since or now
            if now - self._low_since >= LEAK_S:
                self._warn("leak", f"Vacuum lost: {r['vacuum_pct']} % (97-100 % is normal while running).", "crit")
                if ours:
                    self._request_stop(f"vacuum lost ({r['vacuum_pct']} %)")
        else:
            self._low_since = None
            if "leak" in run["warned"]:
                run["warned"].remove("leak")

        if s["temp_on"] and r["temp_f"] >= s["temp_f"]:
            self._hot_since = self._hot_since or now
            if now - self._hot_since >= TEMP_HOLD_S:
                self._request_stop(f"temperature {r['temp_f']} °F reached the {s['temp_f']} °F limit")
        else:
            self._hot_since = None

        if b and b["status"] == "active" and self.batch_done() >= b["target_min"]:
            self._request_stop(f"batch of {b['target_min']} min complete", batch_status="complete")
        if 0 < r["time_left_min"] <= LOW_TIME_MIN:
            more = b and b["status"] == "active" and b["target_min"] - self.batch_done() > r["time_left_min"]
            self._warn("lowtime", f"{r['time_left_min']} min to the 120-min cut-off"
                       + ("; the batch will then wait for Continue" if more else ""))

    def _request_stop(self, reason, batch_status=None):
        if self.pending_stop is None and self.run:
            self.pending_stop = reason
            self._stop_batch_as = batch_status
            self.event("autostop", f"Stopping: {reason}", "info" if batch_status == "complete" else "crit")

    def _stopped(self, now, r):
        prev, run = self.prev, self.run
        last_left = run["left"]
        c = self._ours("stop")
        dropped = self.drop_ts is not None and self.drop_ts >= run["last"] - DROP_BEFORE_S
        if c:
            auto = c[2] == AUTO_STOP
            reason = f"Auto-stop: {self.pending_stop}" if auto else f"Stopped ({c[2]})"
            self._end(now, reason)
            if self.batch and self.batch["status"] == "active":
                if auto and self._stop_batch_as == "complete":
                    self.batch_end("auto-stop", "complete", f"{self.batch['target_min']} min done")
                elif auto:
                    self._pause(reason)
                else:
                    self._pause(f"stopped ({c[2]})", "info")
        elif last_left <= 1:
            self._end(now, "120-min cut-off")
            b = self.batch
            if b and b["status"] == "active":
                b.update(status="waiting", note="Cycle ended at the 120-min cut-off: press Continue or the "
                                                "machine's button", restart_at=None)
                self.event("batch", f"Cycle done at the cut-off; {b['target_min'] - b['done_min']} min of the batch "
                                    "left. Waiting for Continue.", "warn")
                self.save()
        elif dropped and self.drop_ts - run["last"] <= RECONNECT_S and now - self.drop_ts <= RECONNECT_S:
            self._end(now, "Malfunction: the base reset (Bluetooth dropped as it stopped)")
            self._malfunction(now)
        elif dropped:
            self._end(now, "Stopped while the Pi was not connected", run["last"])
            self._pause("the machine stopped while the Pi had lost contact, so the cause is unknown", "warn")
        else:
            # Link still up. Usually the button, but a reset can drop the link a moment later.
            self._end(now, "Stopped at the machine")
            self.stop_seen = (now, "button")
        self.pending_stop, self._stop_batch_as = None, None

    def _malfunction(self, now):
        self.stop_seen = None
        b = self.batch
        if not b or b["status"] != "active":
            self.event("malfunction", "The base reset itself (stopped as the Bluetooth link dropped)", "warn")
            return
        if b["restarts"] >= MAX_RESTARTS:
            self._pause(f"{MAX_RESTARTS} restarts already in this batch; giving up")
            return
        b["restart_at"] = now + SETTLE_S
        self.event("malfunction", f"Malfunction stop; restarting (restart {b['restarts'] + 1})", "warn")
        self.save()

    def _end(self, now, reason, end=None):
        run = self.run
        end = end or now
        rec = {"start": round(run["start"], 1), "end": round(end, 1), "minutes": round((end - run["start"]) / 60, 1),
               "by": run["by"], "max_temp": run["max_temp"], "sealed": run["sealed"],
               "left": run["left"], "reason": reason}
        self.runs.append(rec)
        self._append("runs.jsonl", rec)
        b = self.batch
        if b and b["status"] == "active":
            b["done_min"] += CYCLE_MIN - run["left"]
        self.run, self.cmd = None, None
        long_run = rec["minutes"] >= 5
        self.event("end", f"Run ended after {rec['minutes']:.0f} min. {reason}.",
                   "info" if (reason.startswith("Stopped (") or not long_run) else "warn")
        self.save()

    # ------------------------------------------------------------ once a second
    def tick(self):
        now = self.clock()
        if self.stop_seen and self.stop_seen[1] == "button" and now - self.stop_seen[0] > DROP_BEFORE_S:
            self.stop_seen = None
            self._pause("stopped with the machine's button", "info")
        if self.run and now - self.run["last"] > LOST_S:
            self._warn("lost", "Lost contact with the Source during a run. Nothing can be sent until it "
                               "reconnects; the machine's own 120-min cut-off still applies.", "crit")
        b = self.batch
        if b and b["status"] == "active" and b.get("restart_at") and not self.link and self.drop_ts \
                and now - self.drop_ts > RECONNECT_S:
            self._pause("the Source did not come back on Bluetooth after a malfunction")
