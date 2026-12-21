"""Idle sleep and share indexes: a build that has started finishes, and an index that cannot be built does not keep
a node awake for good (``TOPOS_IDLE_SLEEP_OWED_INDEX_MAX_SECONDS``, 1800; 0 is the rule from before the setting).

Before the bound, a share that should have an index and was not proven served counted as work in hand for ever, so
one build that kept failing kept a hosted node awake at about ten times the cost of a sleeping one; and a build in
progress was not read at all, so a sleep could cut it and throw the work away. Pinned here:

- the setting, and that 0 is exactly the old rule (owed counts for ever; a running build is not counted);
- how long each share has been owed, per share, restarting when it is served and later owed again;
- with the bound on: a share owed for less than the bound is in hand; one owed for longer is a debt that is counted
  and reported and no longer keeps the node awake; a running build is in hand; a start that has not settled is;
- end to end on the client's own check: a node whose one share is never built asks to sleep once the bound and its
  idle time have both passed, and never with the bound at 0; a serving index that owes a refresh delays nothing.
"""
from __future__ import annotations

import asyncio

import pytest

from tests.topos.test_idle_sleep_handshake import IDLE, _requests, _unit
from topos import idle_sleep, start_gate
from topos.permissions_v2 import sharing_readiness


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    for name in (start_gate.ENV, start_gate.QUIET_ENV, start_gate.MAX_ENV):
        monkeypatch.delenv(name, raising=False)
    sharing_readiness.reset()
    start_gate._reset_for_tests()
    yield
    sharing_readiness.reset()
    start_gate._reset_for_tests()


def bound(monkeypatch, seconds) -> None:
    from topos.config import settings as settings_module

    monkeypatch.setattr(settings_module.settings, "topos_idle_sleep_owed_index_max_seconds", seconds, raising=False)


# -- the setting ---------------------------------------------------------------------------------------------------

def test_the_bound_is_1800_by_default_and_zero_or_more(monkeypatch):
    from topos.config.settings import Settings

    monkeypatch.setenv("TOPOS_KEY", "test-key")
    monkeypatch.delenv("TOPOS_IDLE_SLEEP_OWED_INDEX_MAX_SECONDS", raising=False)
    assert Settings(_env_file=None).topos_idle_sleep_owed_index_max_seconds == 1800
    monkeypatch.setenv("TOPOS_IDLE_SLEEP_OWED_INDEX_MAX_SECONDS", "0")
    assert Settings(_env_file=None).topos_idle_sleep_owed_index_max_seconds == 0
    for raw, expected in ((600, 600), (0, 0), (-5, 0), ("many", 1800), (None, 1800)):
        bound(monkeypatch, raw)
        assert idle_sleep.owed_index_max_seconds() == expected


# -- how long a share has been owed --------------------------------------------------------------------------------

def test_each_share_is_timed_from_when_it_was_first_seen_owed_and_again_after_it_was_served(tmp_path):
    now = [1000.0]

    def owed():
        return sharing_readiness.owed(1800, clock=lambda: now[0])

    assert owed() == (0, 0)                                        # the grants are not known yet
    sharing_readiness.note_grants(tmp_path, ["share-a", "share-b"])
    assert owed() == (2, 2)
    now[0] += 1799
    assert owed() == (2, 2)
    now[0] += 1
    assert owed() == (2, 0)                                        # both owed for the whole bound
    sharing_readiness.note_served(tmp_path, "share-a")
    assert owed() == (1, 0)
    sharing_readiness.note_unserved(tmp_path, "share-a")           # dropped again later: its own clock starts again
    assert owed() == (2, 1)
    now[0] += 1800
    assert owed() == (2, 0)
    sharing_readiness.note_ended(tmp_path, "share-b")              # no longer a share that should have one
    assert owed() == (1, 0)


# -- what counts ---------------------------------------------------------------------------------------------------

def test_with_the_bound_at_zero_the_rule_is_the_old_one():
    assert idle_sleep.LocalWork(indexes_owed=1).in_hand is True              # for ever
    assert idle_sleep.LocalWork(indexes_owed=1).indexes_in_debt == 0
    assert idle_sleep.LocalWork().in_hand is False


def test_with_the_bound_on_an_owed_share_counts_only_within_it():
    fresh = idle_sleep.LocalWork(indexes_owed=2, owed_index_max_seconds=1800, indexes_owed_within_bound=1)
    assert fresh.in_hand is True and fresh.indexes_in_debt == 1
    old = idle_sleep.LocalWork(indexes_owed=2, owed_index_max_seconds=1800, indexes_owed_within_bound=0)
    assert old.in_hand is False and old.indexes_in_debt == 2                # a recorded debt, not work in hand


def test_a_running_build_and_an_unsettled_start_are_work_in_hand():
    assert idle_sleep.LocalWork(build_running=True).in_hand is True
    assert idle_sleep.LocalWork(start_settled=False).in_hand is True


def test_local_work_reads_the_bound_the_build_slot_and_the_gate(monkeypatch, tmp_path):
    from topos.permissions_v2 import search_index

    bound(monkeypatch, 1800)
    sharing_readiness.note_grants(tmp_path, ["share-a"])
    work = idle_sleep.local_work()
    assert (work.indexes_owed, work.indexes_owed_within_bound, work.owed_index_max_seconds) == (1, 1, 1800)
    assert work.in_hand is True and work.build_running is False and work.start_settled is True
    for name in list(sharing_readiness._owed_since):               # ...and half an hour later it is still not built
        sharing_readiness._owed_since[name] -= 1801
    work = idle_sleep.local_work()
    assert (work.indexes_owed, work.indexes_owed_within_bound, work.indexes_in_debt) == (1, 0, 1)
    assert work.in_hand is False
    assert search_index.BUILD_SLOT.acquire(blocking=False)
    try:
        assert idle_sleep.local_work().build_running is True and idle_sleep.local_work().in_hand is True
        bound(monkeypatch, 0)                                      # the old rule: a running build is not read...
        old = idle_sleep.local_work()
        assert old.build_running is False and old.in_hand is True  # ...and the owed share counts for ever
    finally:
        search_index.BUILD_SLOT.release()
    monkeypatch.setenv(start_gate.ENV, "on")
    monkeypatch.setenv(start_gate.MAX_ENV, "1000000000")
    bound(monkeypatch, 1800)
    assert idle_sleep.local_work().start_settled is False and idle_sleep.local_work().in_hand is True


def test_readiness_goes_on_naming_a_share_in_debt(monkeypatch, tmp_path):
    bound(monkeypatch, 1800)
    sharing_readiness.note_grants(tmp_path, ["share-a", "share-b"])
    sharing_readiness.note_served(tmp_path, "share-b")
    idle_sleep.local_work()
    for name in list(sharing_readiness._owed_since):
        sharing_readiness._owed_since[name] -= 5000
    assert idle_sleep.local_work().in_hand is False
    built = sharing_readiness.build()
    assert built["share_indexes"] == {"ready": 1, "total": 2} and built["unserved_grants"] == ["share-a"]
    assert built["catching_up"] is True                            # the control plane still sees it catching up


# -- on the client's own check --------------------------------------------------------------------------------------

def owed_work(clock, started: float, *, limit: int, building=lambda: False):
    """A node with one share that is never built, as ``local_work`` would read it at the clock's time."""
    def read():
        within = 1 if limit > 0 and clock.now - started < limit else 0
        return idle_sleep.LocalWork(owner_idle_seconds=10**6, indexes_owed=1, owed_index_max_seconds=limit,
                                    indexes_owed_within_bound=within, build_running=building())
    return read


@pytest.mark.asyncio
async def test_a_node_whose_share_is_never_built_asks_once_the_bound_and_its_idle_time_have_passed(monkeypatch, caplog):
    client, _state, clock, ws = _unit(monkeypatch)
    started = clock.now
    client.local_work = owed_work(clock, started, limit=1800)
    check = idle_sleep.CHECK_SECONDS                               # the client's own cadence: every 5 s
    asked_at = None
    with caplog.at_level("WARNING", logger="topos.control_plane_client"):
        while clock.now - started < 1800 + IDLE + 60:
            clock.advance(check)
            await client._idle_check()
            if _requests(ws):
                asked_at = clock.now - started
                break
    # In hand for the whole bound (the idle clock keeps starting again), then idle for the whole setting. The idle
    # clock runs from the last check that saw the share in hand, so the ask is at most one check early.
    assert asked_at is not None and 1800 + IDLE - check <= asked_at <= 1800 + IDLE
    assert len(_requests(ws)) == 1
    assert any("1 share index(es) still owed" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_with_the_bound_at_zero_that_node_never_asks(monkeypatch):
    client, _state, clock, ws = _unit(monkeypatch)
    client.local_work = owed_work(clock, clock.now, limit=0)
    for _ in range(200):
        clock.advance(IDLE)
        await client._idle_check()
    assert _requests(ws) == []


@pytest.mark.asyncio
async def test_a_node_with_a_build_running_does_not_ask_until_it_has_published(monkeypatch):
    client, state, clock, ws = _unit(monkeypatch)
    building = [True]
    client.local_work = lambda: idle_sleep.LocalWork(owner_idle_seconds=10**6, owed_index_max_seconds=1800,
                                                     build_running=building[0])
    clock.advance(10 * IDLE)
    await client._idle_check()
    assert _requests(ws) == []
    building[0] = False                                            # published
    await client._idle_check()
    assert _requests(ws) == []                                     # the idle clock started again at the build
    clock.advance(IDLE)
    await client._idle_check()
    assert len(_requests(ws)) == 1


@pytest.mark.asyncio
async def test_a_serving_index_that_owes_a_refresh_does_not_delay_the_ask(monkeypatch, tmp_path):
    """The refresh loop's queue is not read by idle sleep; with durable debt on, the build is made after the next
    start (``tests/topos/test_cheap_restarts_durable_debt.py``)."""
    bound(monkeypatch, 1800)
    sharing_readiness.note_grants(tmp_path, ["share-a"])
    sharing_readiness.note_served(tmp_path, "share-a")              # serving; what it owes is in the loop's queue
    client, _state, clock, ws = _unit(monkeypatch)
    real = idle_sleep.local_work()
    assert real.in_hand is False and real.indexes_owed == 0
    client.local_work = lambda: idle_sleep.LocalWork(owner_idle_seconds=10**6, indexes_owed=real.indexes_owed,
                                                     owed_index_max_seconds=real.owed_index_max_seconds)
    clock.advance(IDLE)
    await client._idle_check()
    assert len(_requests(ws)) == 1
    await asyncio.sleep(0)
