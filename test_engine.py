"""Batch and run rules on a fake clock, replaying the patterns engine.py describes.
Run:  uv run --with pytest pytest -q test_engine.py   (or: python test_engine.py)"""

import tempfile
from pathlib import Path

import engine as E


class Sim:
    """A fake machine + link feeding an Engine, one call per event."""

    def __init__(self):
        self.t = 1_000_000.0
        self.dir = Path(tempfile.mkdtemp())
        self.e = E.Engine(self.dir, clock=lambda: self.t)
        self.e.on_link(True)

    def wait(self, s):
        self.t += s
        self.e.tick()

    def read(self, running, left=None, vac=100, temp=95, fault=0):
        if left is None:
            left = 118 if running else 0
        self.e.on_reading({"temp_f": temp, "time_left_min": left, "vacuum_pct": vac, "fault": fault,
                           "running": running, "ts": self.t})

    def link(self, up):
        self.e.on_link(up)

    def send(self, expect):
        """Carry out what the engine wants, like server.py does; the machine obeys."""
        w = self.e.want()
        assert (w and w[0]) == expect, (w, expect)
        if not w:
            return
        who = E.AUTO_RESTART if w[0] == "start" else E.AUTO_STOP
        self.e.note_command(w[0], who)
        self.read(w[0] == "start", left=120 if w[0] == "start" else 0, vac=97)
        self.e.command_done(w[0], who, True)

    def kinds(self):
        return [ev["kind"] for ev in self.e.events]


def batch_running(minutes=360):
    s = Sim()
    s.read(False)
    s.read(True, left=120, vac=10)       # started with the button
    assert s.e.batch_start(minutes, "test") is False
    s.wait(2)
    s.read(True, left=120, vac=98)
    return s


def malfunction(s):
    """As on 12-07 10:35: running at the pump kick, link drops, back stopped."""
    s.read(True, left=118, vac=98)
    s.wait(3)
    s.link(False)
    s.wait(20)
    s.link(True)
    s.read(False, vac=94, temp=75)


def test_malfunction_restarts():
    s = batch_running()
    for n in range(1, 4):
        malfunction(s)
        assert s.e.want() is None                 # settling first
        s.wait(E.SETTLE_S)
        s.send("start")
        assert s.e.batch["restarts"] == n and s.e.batch["status"] == "active"
    assert s.e.run["by"] == E.AUTO_RESTART


def test_link_drop_alone_does_nothing():
    s = batch_running()
    for _ in range(6):                            # 12-07 10:41-10:50: drops while it kept running
        s.wait(60)
        s.link(False)
        s.wait(15)
        s.link(True)
        s.read(True, left=110)
    assert s.e.want() is None and s.e.batch["status"] == "active" and s.e.run


def test_button_stop_pauses():
    s = batch_running()
    s.wait(600)
    s.read(True, left=108)
    s.wait(1)
    s.read(False)                                 # link stayed up: the button
    s.wait(E.DROP_BEFORE_S + 1)
    assert s.e.batch["status"] == "paused" and s.e.want() is None


def test_stop_then_drop_is_malfunction():
    s = batch_running()
    s.read(True, left=117)
    s.wait(1)
    s.read(False)                                 # stop notified just before the reset
    s.wait(2)
    s.link(False)
    s.wait(20)
    s.link(True)
    s.read(False)
    s.wait(E.SETTLE_S)
    s.send("start")
    assert s.e.batch["restarts"] == 1


def test_unplugged_overnight_never_restarts():
    s = batch_running()
    s.read(True, left=100)
    s.link(False)
    s.wait(3600)
    s.wait(3600 * 12)
    s.link(True)
    s.read(False)
    s.wait(10)
    assert s.e.want() is None and s.e.batch["status"] == "paused"


def test_cutoff_waits_then_button_continues():
    s = batch_running(360)
    s.read(True, left=1)
    s.wait(30)
    s.read(False)
    assert s.e.batch["status"] == "waiting" and s.e.want() is None
    assert s.e.batch["done_min"] == 119
    s.wait(120)
    s.read(True, left=120)                        # held the button for Turbo: batch takes it
    assert s.e.batch["status"] == "active"


def test_batch_completes_and_stops():
    s = batch_running(30)
    s.read(True, left=95)                         # 25 min
    assert s.e.want() is None
    s.read(True, left=90)                         # 30 min
    s.send("stop")
    assert s.e.batch["status"] == "complete"


def test_restart_that_does_not_take_gives_up():
    s = batch_running()
    malfunction(s)
    for i in range(E.MAX_FAILS):
        s.wait(E.SETTLE_S)
        w = s.e.want()
        assert w and w[0] == "start", (i, w)
        s.e.note_command("start", E.AUTO_RESTART)
        s.read(False)
        s.e.command_done("start", E.AUTO_RESTART, False, "still stopped")
    assert s.e.batch["status"] == "paused" and s.e.want() is None


def test_restart_that_does_not_seal_is_stopped():
    s = batch_running()
    malfunction(s)
    s.wait(E.SETTLE_S)
    s.send("start")
    for _ in range(8):
        s.wait(10)
        s.read(True, left=120, vac=5)
    assert s.e.want()[0] == "stop"
    s.send("stop")
    assert s.e.batch["status"] == "paused"


def test_restart_cap():
    s = batch_running()
    s.e.batch["restarts"] = E.MAX_RESTARTS
    malfunction(s)
    assert s.e.batch["status"] == "paused"


def test_survives_server_restart():
    s = batch_running()
    malfunction(s)
    e2 = E.Engine(s.dir, clock=lambda: s.t)       # the service restarted meanwhile
    e2.on_link(True)
    e2.on_reading({"temp_f": 75, "time_left_min": 0, "vacuum_pct": 94, "fault": 0, "running": False, "ts": s.t})
    assert e2.batch["status"] == "active" and e2.want() is None   # unsure now, so no restart


def test_temperature_limit():
    s = batch_running()
    s.e.update_settings({"temp_on": True, "temp_f": 108}, "test")
    s.read(True, left=100, temp=109)
    s.wait(E.TEMP_HOLD_S)
    s.read(True, left=100, temp=109)
    s.send("stop")
    assert s.e.batch["status"] == "paused"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
