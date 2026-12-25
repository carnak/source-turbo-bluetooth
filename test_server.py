"""The link watchdog: a link BlueZ calls connected but that gives no data is dropped.

  uv run --with pytest --with bleak --with aiohttp pytest -q test_server.py
"""

import asyncio

import pytest

import engine as E
import server as S


class DeadLink:
    """A link BlueZ calls connected: every read fails at once, and no disconnect comes."""

    def __init__(self, good_reads=1):
        self.good = good_reads

    async def read_status(self):
        if self.good > 0:
            self.good -= 1
            return bytes([105, 0, 107, 0, 99, 0, 0, 1])
        raise ConnectionError("Not connected")

    async def read_altitude(self):
        return bytes([102, 0])

    async def write_action(self, v):
        raise ConnectionError("Not connected")

    async def start_notify(self, cb):
        pass


class LiveLink(DeadLink):
    def __init__(self):
        super().__init__(good_reads=10**9)


@pytest.fixture
def fast(monkeypatch, tmp_path):
    monkeypatch.setattr(S, "POLL_S", 0.05)
    monkeypatch.setattr(S, "LINK_STALE_S", 0.3)
    monkeypatch.setattr(S, "DATA_DIR", tmp_path / "logs")
    return S.State(E.Engine(tmp_path / "state"))


def test_dead_link_raises_stale(fast):
    st = fast
    with pytest.raises(S.LinkStale):
        asyncio.run(asyncio.wait_for(S.session(st, DeadLink(), asyncio.Event()), 5))
    assert st.link is None and st.eng.link is False


def test_live_link_is_kept(fast):
    st = fast

    async def run():
        gone = asyncio.Event()
        task = asyncio.create_task(S.session(st, LiveLink(), gone))
        await asyncio.sleep(1.0)            # three stale windows: polls keep it fresh
        assert not task.done()
        gone.set()
        await asyncio.wait_for(task, 2)

    asyncio.run(run())
    assert st.reading["running"] is True


def test_stale_counts_from_session_start(fast):
    """An old reading from an earlier connection must not end a new session at once."""
    st = fast
    st.reading = {"ts": 0}

    async def run():
        gone = asyncio.Event()
        task = asyncio.create_task(S.session(st, DeadLink(good_reads=0), gone))
        await asyncio.sleep(0.15)
        assert not task.done()
        with pytest.raises(S.LinkStale):
            await asyncio.wait_for(task, 3)

    asyncio.run(run())
