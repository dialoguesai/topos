"""The PII disclosure sweep's full walk, across restarts (``TOPOS_DISCLOSURE_VERIFY_KEPT``, off by default).

The sweep makes a full walk (every row read, every hash checked) after startup and every six hours, and pending
walks in between. "When did the last full walk finish" was a local variable, so every start made one, however
recently the last had finished. A node that is put to sleep and started on demand starts many times a day.

With the setting on, ``engine_config`` keeps that time and the layer version it ran under. Pinned here:

- off: every start walks in full first, as it always did, and nothing is kept;
- on: a start within six hours of a finished full walk begins with a pending walk, and the next full walk comes
  when it would have come had the process never stopped;
- a full walk is made at once whenever the kept time cannot be trusted to mean "this layer checked every row
  recently": another layer version, a time in the future, an unreadable value, a walk that did not finish.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from topos import runtime_shutdown
from topos.disclosure import disclosure_sweep

HOUR = 3600.0


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "node.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE engine_config (key TEXT PRIMARY KEY, value TEXT)")
    return path


def one_start(monkeypatch, database, *, wall: float, walks_wanted: int = 1, finished: bool = True) -> list[str]:
    """One process's worth of the sweep's loop: the modes of the walks it made before the node stopped."""
    walks: list[str] = []

    async def run_sweep(connect, *, mode, stop=None, client=None):
        walks.append(mode)
        return {"finished": finished, "unavailable": not finished}

    monkeypatch.setattr(disclosure_sweep, "run_sweep", run_sweep)
    monkeypatch.setattr(runtime_shutdown, "is_shutdown_requested", lambda: len(walks) >= walks_wanted)
    asyncio.run(disclosure_sweep._catch_up(lambda: sqlite3.connect(database), delay=0, recheck=0.0, poll=0.001,
                                           wall=lambda: wall))
    return walks


def kept(database):
    with sqlite3.connect(database) as conn:
        row = conn.execute("SELECT value FROM engine_config WHERE key=?", (disclosure_sweep.VERIFIED_KEY,)).fetchone()
    return None if row is None else json.loads(row[0])


def test_off_by_default_every_start_walks_in_full_and_nothing_is_kept(monkeypatch, database):
    monkeypatch.delenv(disclosure_sweep.KEEP_ENV, raising=False)
    assert disclosure_sweep.keeps_verify_time() is False
    for minute in range(3):
        assert one_start(monkeypatch, database, wall=1_000_000.0 + 60 * minute) == ["verify"]
    assert kept(database) is None


def test_three_starts_in_ten_minutes_make_one_full_walk(monkeypatch, database):
    monkeypatch.setenv(disclosure_sweep.KEEP_ENV, "on")
    assert one_start(monkeypatch, database, wall=1_000_000.0) == ["verify"]
    assert kept(database) == {"at": 1_000_000, "version": disclosure_sweep._layer_version()}
    assert one_start(monkeypatch, database, wall=1_000_300.0) == ["pending"]
    assert one_start(monkeypatch, database, wall=1_000_600.0) == ["pending"]
    assert kept(database)["at"] == 1_000_000                       # a pending walk moves nothing


def test_the_next_full_walk_comes_six_hours_after_the_last_whatever_the_restarts(monkeypatch, database):
    monkeypatch.setenv(disclosure_sweep.KEEP_ENV, "on")
    one_start(monkeypatch, database, wall=1_000_000.0)
    assert one_start(monkeypatch, database, wall=1_000_000.0 + 6 * HOUR - 1) == ["pending"]
    assert one_start(monkeypatch, database, wall=1_000_000.0 + 6 * HOUR) == ["verify"]
    assert kept(database)["at"] == 1_000_000 + int(6 * HOUR)


def test_within_one_run_the_full_walk_still_returns_on_its_interval(monkeypatch, database):
    monkeypatch.setenv(disclosure_sweep.KEEP_ENV, "on")
    one_start(monkeypatch, database, wall=1_000_000.0)
    walks: list[str] = []
    now = [0.0]

    async def run_sweep(connect, *, mode, stop=None, client=None):
        walks.append(mode)
        now[0] += 2 * HOUR                                           # each walk, two hours of this process's life
        return {"finished": True, "unavailable": False}

    monkeypatch.setattr(disclosure_sweep, "run_sweep", run_sweep)
    monkeypatch.setattr(runtime_shutdown, "is_shutdown_requested", lambda: len(walks) >= 4)
    asyncio.run(disclosure_sweep._catch_up(lambda: sqlite3.connect(database), delay=0, recheck=0.0, poll=0.001,
                                           clock=lambda: now[0], wall=lambda: 1_000_000.0 + HOUR))
    # Started one hour after the last full walk: pending until six hours have passed since it, then in full.
    assert walks == ["pending", "pending", "pending", "verify"]


@pytest.mark.parametrize("value", [
    json.dumps({"at": 1_000_000, "version": "some-other-layer"}),     # every stored hash now reads as out of date
    json.dumps({"at": 2_000_000, "version": "current"}),             # a time in the future: the clock went back
    json.dumps({"at": "yesterday", "version": "current"}),
    json.dumps({"at": -5, "version": "current"}),
    json.dumps(["not", "an", "object"]),
    "not json",
])
def test_a_kept_time_that_cannot_be_trusted_means_a_full_walk(monkeypatch, database, value):
    monkeypatch.setenv(disclosure_sweep.KEEP_ENV, "on")
    value = value.replace('"current"', json.dumps(disclosure_sweep._layer_version()))
    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO engine_config VALUES (?, ?)", (disclosure_sweep.VERIFIED_KEY, value))
    assert one_start(monkeypatch, database, wall=1_000_300.0) == ["verify"]


def test_a_full_walk_that_did_not_finish_keeps_nothing(monkeypatch, database):
    monkeypatch.setenv(disclosure_sweep.KEEP_ENV, "on")
    assert one_start(monkeypatch, database, wall=1_000_000.0, finished=False) == ["verify"]
    assert kept(database) is None
    assert one_start(monkeypatch, database, wall=1_000_060.0) == ["verify"]


def test_what_is_kept_is_when_the_walk_began_not_when_it_finished(monkeypatch, database):
    """The in-process rule counts from the walk's start (``last_verify = started``). The kept time is the same
    instant on the wall clock, so a row edited while a long walk ran waits no longer after a restart than without."""
    monkeypatch.setenv(disclosure_sweep.KEEP_ENV, "on")
    wall = [1_000_000.0]
    walks: list[str] = []

    async def run_sweep(connect, *, mode, stop=None, client=None):
        walks.append(mode)
        wall[0] += 2 * HOUR                                              # a first walk over a backlog: two hours
        return {"finished": True, "unavailable": False}

    monkeypatch.setattr(disclosure_sweep, "run_sweep", run_sweep)
    monkeypatch.setattr(runtime_shutdown, "is_shutdown_requested", lambda: len(walks) >= 1)
    asyncio.run(disclosure_sweep._catch_up(lambda: sqlite3.connect(database), delay=0, recheck=0.0, poll=0.001,
                                           wall=lambda: wall[0]))
    assert kept(database)["at"] == 1_000_000                             # the start, not 1,007,200
    # A restart right after: four hours of the six are left, counted from the start, as in the process that ran it.
    assert one_start(monkeypatch, database, wall=1_000_000.0 + 6 * HOUR - 1) == ["pending"]
    assert one_start(monkeypatch, database, wall=1_000_000.0 + 6 * HOUR) == ["verify"]


def test_what_is_kept_is_a_time_and_a_version(monkeypatch, database):
    monkeypatch.setenv(disclosure_sweep.KEEP_ENV, "on")
    one_start(monkeypatch, database, wall=1_000_000.4)
    assert set(kept(database)) == {"at", "version"} and isinstance(kept(database)["at"], int)
    with sqlite3.connect(database) as conn:
        assert disclosure_sweep.verified_age(conn, now=1_000_090.0) == pytest.approx(90.0)
        conn.execute("DROP TABLE engine_config")
        assert disclosure_sweep.verified_age(conn, now=1_000_090.0) is None
