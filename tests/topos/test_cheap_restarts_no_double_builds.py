"""After a start, a share's index is built once, and a build file a dead run left is gone before anything is served.

Measured on a start of 30 Nov 2026 where two shares had no index: each was built twice (149 s then 111 s; 106 s then
88 s), from two separate defects:

1. the start-up queue asked again for the share whose build was running (it has no file yet, so it read as missing),
   and a share asked for during its own build is built once more;
2. the refresh loop's restore, queued because the file was gone, rebuilt a share the queue had published a second
   earlier, before the next observation could settle it.

The fix for the second skips a build when the index is back and passes the request path's own basis check. A skip is
only ever a build not made: these tests also hold that a file failing that check is still rebuilt, and that an index
a skip left in place answers a recipient no more than it did before (the request makes its own checks).

Ten in-process shares over one invented corpus, the fixture of ``tests/permissions_v2/test_n3_many_shares.py``.
"""
from __future__ import annotations

import sqlite3
import threading
from types import SimpleNamespace

import pytest

from tests.permissions_v2.test_n3_many_shares import (SHARES, identities, many, protection_change,  # noqa: F401
                                                      restore_loop, search, slow_builds, spy_builds)
from topos.permissions_v2 import refresh_loop
from topos.permissions_v2.refresh_loop import DROP_CAUSES, GONE_CAUSES, REFRESH_CAUSES
from topos.permissions_v2.search_index import _file_state, index_path, purge
from topos.storage.db.write_gate import db_write_lock


def another_protection_change(node, record_id: str) -> None:
    with sqlite3.connect(node.corpus.path) as conn:
        conn.execute("INSERT INTO owner_only_records(canonical_table, record_id) VALUES('conversation_messages',?)",
                     (record_id,))


def drop_every_index(node, loop) -> None:
    loop.observe(node.index)
    protection_change(node)
    assert node.index.sweep(now=node.now[0]) == len(SHARES)
    loop.observe(node.index)
    assert set(loop._pending) == set(SHARES)


# -- defect 1: the start-up queue and a build already in hand ----------------------------------------------------

def test_a_start_with_two_missing_indexes_runs_exactly_two_builds(many, monkeypatch):  # noqa: F811
    node, rebuilds = many
    for grant in (SHARES[1], SHARES[6]):
        purge(node.index.root, grant)
    building = slow_builds(monkeypatch, 0.3)
    built = spy_builds(monkeypatch)
    asked = refresh_loop.restore_at_start(node.runtime, state={})          # the start-up restore's first round
    assert sorted(asked) == [SHARES[1], SHARES[6]]
    assert building.wait(5)                                               # one is building, one is queued
    assert refresh_loop.queue_missing_indexes(node.runtime) == []          # 60 s later: neither is asked for again
    assert rebuilds.wait_idle(30)
    assert sorted(built) == [SHARES[1], SHARES[6]]
    assert all(index_path(node.index.root, grant).exists() for grant in SHARES)


def test_a_share_with_no_index_and_no_build_in_hand_is_still_asked_for(many, monkeypatch):  # noqa: F811
    node, rebuilds = many
    purge(node.index.root, SHARES[3])
    built = spy_builds(monkeypatch)
    assert refresh_loop.queue_missing_indexes(node.runtime) == [SHARES[3]]
    assert rebuilds.wait_idle(30) and built == [SHARES[3]]


# -- defect 2: a restore queued for a drop, and an index that is back --------------------------------------------

def test_a_restore_builds_nothing_for_a_share_whose_index_is_back_and_proven(many, monkeypatch):  # noqa: F811
    node, rebuilds = many
    loop = restore_loop(node)
    drop_every_index(node, loop)
    rebuilds.request([SHARES[0], SHARES[1]])                               # the owner-change queue publishes two
    assert rebuilds.wait_idle(30)
    before = identities(node)
    built = spy_builds(monkeypatch)
    receipt = loop.run_pending()                                           # no observation in between: the race
    assert [grant.grant_id for grant in receipt.grants] == SHARES[2:]
    assert built == SHARES[2:]
    after = identities(node)
    assert (after[SHARES[0]], after[SHARES[1]]) == (before[SHARES[0]], before[SHARES[1]])   # the files left alone
    assert not loop._pending


def test_a_pass_that_builds_nothing_writes_no_receipt_and_spends_no_rate_limit(many, monkeypatch):  # noqa: F811
    node, rebuilds = many
    loop = restore_loop(node)
    drop_every_index(node, loop)
    rebuilds.request(list(SHARES))
    assert rebuilds.wait_idle(60)
    built = spy_builds(monkeypatch)
    assert loop.run_pending() is None
    assert built == [] and not loop._pending
    assert loop._last_restore_at is None                                   # a drop right after is restored at once


def test_a_file_that_fails_the_basis_check_is_still_rebuilt(many, monkeypatch):  # noqa: F811
    node, rebuilds = many
    loop = restore_loop(node)
    drop_every_index(node, loop)
    rebuilds.request([SHARES[0]])
    assert rebuilds.wait_idle(30)                                          # back...
    another_protection_change(node, "zy")                                  # ...and stale again: the clock moved
    stale = identities(node)[SHARES[0]]
    built = spy_builds(monkeypatch)
    receipt = loop.run_pending()
    assert SHARES[0] in built
    assert {grant.grant_id: grant.state for grant in receipt.grants}[SHARES[0]] == "ready"
    assert identities(node)[SHARES[0]] != stale
    assert search(node, 0)[1] is None                                      # and it serves: built under the new clock


def test_the_builds_an_index_owes_while_it_serves_are_never_settled_by_the_check(many, monkeypatch):  # noqa: F811
    """Such an index passes the basis check by definition; settling it there would lose the build."""
    node, _rebuilds = many
    assert GONE_CAUSES == DROP_CAUSES - REFRESH_CAUSES
    assert not GONE_CAUSES & {"review_added", "members_narrowed", "facts_changed", "interest_changed",
                              "goal_field_changed"}
    loop = restore_loop(node)
    loop.observe(node.index)
    for cause in ("review_added", "members_narrowed", "facts_changed", "interest_changed"):
        with loop._lock:
            loop._pending[SHARES[5]] = {"causes": {cause}, "attempts": 0, "not_before": 0.0,
                                        "first_drop_at": node.now[0]}
        built = spy_builds(monkeypatch)
        receipt = loop.run_pending()
        assert built == [SHARES[5]] and [grant.grant_id for grant in receipt.grants] == [SHARES[5]], cause


def test_an_entry_is_kept_when_its_index_is_dropped_between_the_check_and_the_settle(many, monkeypatch):  # noqa: F811
    node, rebuilds = many
    loop = restore_loop(node)
    drop_every_index(node, loop)
    rebuilds.request([SHARES[0]])
    assert rebuilds.wait_idle(30)
    real = loop._back_and_proven

    def proven_then_dropped(grant_id):
        state = real(grant_id)
        if grant_id == SHARES[0]:
            purge(node.index.root, grant_id)                               # a sweep dropped it right after the check
        return state

    monkeypatch.setattr(loop, "_back_and_proven", proven_then_dropped)
    built = spy_builds(monkeypatch)
    loop.run_pending()
    assert SHARES[0] in built                                              # not settled: restored in the same pass


# -- a cause that arrives while the check runs ---------------------------------------------------------------------

def _settle_with_a_cause_arriving(many, monkeypatch, cause: str, *, durable: bool = False):
    """A restore queued for a drop, its index back and proven, and one more cause added to the SAME pending entry
    while the check runs outside the loop's lock: what the sweep's observation and the interest, fact and
    goal-field requests do (``setdefault`` on the entry, then ``add``)."""
    import json
    from topos.permissions_v2.refresh_loop import STATE_FILE, RefreshLoop, RefreshSettings, protection_sync

    node, rebuilds = many
    settings = RefreshSettings(restore=True, debounce=0, min_interval=0, max_defer=0, backoff=10, max_backoff=40,
                               max_attempts=3, full_hours=None, durable_debt=durable)
    loop = RefreshLoop(ledger=node.ledger, root=node.index.root, index=lambda: node.index, worker=None,
                       settings=settings, clock=lambda: node.now[0], sync_protection=protection_sync(node.protocol))
    drop_every_index(node, loop)
    rebuilds.request([SHARES[0]])
    assert rebuilds.wait_idle(30)
    with loop._lock:
        loop._pending = {SHARES[0]: loop._pending[SHARES[0]]}
    real = loop._back_and_proven

    def proven_while_a_cause_arrives(grant_id):
        state = real(grant_id)
        assert state is not None                                           # back, and proven
        with loop._lock:                                                   # another thread, in the real loop
            entry = loop._pending.setdefault(grant_id, {"causes": set(), "attempts": 0, "not_before": 0.0,
                                                        "first_drop_at": node.now[0]})
            entry["causes"].add(cause)
        return state

    monkeypatch.setattr(loop, "_back_and_proven", proven_while_a_cause_arrives)
    seen_at_build: list = []
    built = spy_builds(monkeypatch)
    real_rebuild = node.index.rebuild

    def rebuild(grant_id, *, now=None):
        if durable:
            seen_at_build.append(json.loads((node.index.root / STATE_FILE).read_text("utf-8")).get("owed"))
        return real_rebuild(grant_id, now=now)

    monkeypatch.setattr(node.index, "rebuild", rebuild)
    receipt = loop.run_pending()
    return node, loop, receipt, built, seen_at_build


@pytest.mark.parametrize("cause", ["interest_changed", "facts_changed"])
def test_a_cause_added_while_the_check_runs_is_not_settled_away_with_the_drop(many, monkeypatch, cause):  # noqa: F811
    _node, loop, receipt, built, _seen = _settle_with_a_cause_arriving(many, monkeypatch, cause)
    assert receipt is not None                                             # not settled: still owed, so it is built
    assert built == [SHARES[0]]
    assert cause in receipt.cause_classes and [grant.grant_id for grant in receipt.grants] == [SHARES[0]]
    assert not loop._pending                                               # paid by that build, not dropped unpaid


def test_with_durable_debt_the_state_file_still_names_that_share_until_it_is_built(many, monkeypatch):  # noqa: F811
    import json
    from topos.permissions_v2.refresh_loop import STATE_FILE

    node, loop, receipt, built, seen_at_build = _settle_with_a_cause_arriving(many, monkeypatch, "interest_changed",
                                                                              durable=True)
    assert built == [SHARES[0]] and receipt is not None
    assert len(seen_at_build) == 1 and "interest_changed" in seen_at_build[0][SHARES[0]]   # on disk when it built
    assert json.loads((node.index.root / STATE_FILE).read_text("utf-8"))["owed"] is None   # and paid after


# -- never fail open: a skip is a build not made, nothing more ---------------------------------------------------

def test_an_index_a_wrong_skip_left_in_place_still_answers_nobody(many, monkeypatch):  # noqa: F811
    """If the skip ever came to stand for the request path's proof, this fails: here the skip is forced to say
    "proven" for a stale file, and a recipient's search of that share must still be refused."""
    node, rebuilds = many
    loop = restore_loop(node)
    drop_every_index(node, loop)
    rebuilds.request([SHARES[0]])
    assert rebuilds.wait_idle(30)
    assert search(node, 0)[1] is None                                      # current: it serves
    another_protection_change(node, "zx")                                  # stale: every basis binds the clock
    path = index_path(node.index.root, SHARES[0])
    monkeypatch.setattr(loop, "_back_and_proven",
                        lambda grant_id: _file_state(index_path(node.index.root, grant_id)))
    with loop._lock:
        loop._pending = {SHARES[0]: loop._pending[SHARES[0]]}
    built = spy_builds(monkeypatch)
    assert loop.run_pending() is None and built == []                      # the (wrong) skip: nothing built
    output, refused = search(node, 0)
    assert output is None and refused is not None                          # the request's own check refuses it
    assert not path.exists() or search(node, 0)[0] is None                 # and nothing of it is ever returned


def test_the_check_the_skip_makes_is_the_request_paths_own(many, monkeypatch):  # noqa: F811
    node, rebuilds = many
    loop = restore_loop(node)
    drop_every_index(node, loop)
    rebuilds.request([SHARES[0]])
    assert rebuilds.wait_idle(30)
    calls = []
    real = node.index.check_own

    def check_own(grant_id, authority, **how):
        calls.append((grant_id, how.get("members")))
        return real(grant_id, authority, **how)

    monkeypatch.setattr(node.index, "check_own", check_own)
    with loop._lock:
        loop._pending = {SHARES[0]: loop._pending[SHARES[0]]}
    assert loop.run_pending() is None
    assert calls == [(SHARES[0], False)]


# -- a build file a dead run left --------------------------------------------------------------------------------

def test_a_leftover_build_file_is_gone_as_soon_as_the_runtime_makes_its_index_service(many, monkeypatch):  # noqa: F811
    from topos.permissions_v2 import search_index
    from topos.permissions_v2.runtime import Runtime

    node, _rebuilds = many
    root = node.index.root
    leftover = root / ".build-0011223344556677.db"
    leftover.write_bytes(b"term bags in plain text")
    in_flight = search_index._build_file(root)                              # a build of this process, mid-write
    in_flight.write_bytes(b"being written")
    runtime = object.__new__(Runtime)
    runtime.pid = __import__("os").getpid()
    runtime.protocol = node.protocol
    runtime._message_search_index = None
    runtime._sweeper = None
    runtime._sweeper_stop = threading.Event()
    runtime._refresh = None
    monkeypatch.setattr(runtime, "evidence_reviews",
                        lambda require_existing=True: SimpleNamespace(resolver=node.index.resolver,
                                                                      reviews=node.index.reviews))
    gate_held: list[bool] = []
    real_shred = search_index.shred_orphan_builds

    def shred(found_root):
        gate_held.append(db_write_lock()._is_owned())
        return real_shred(found_root)

    monkeypatch.setattr(search_index, "shred_orphan_builds", shred)
    try:
        service = runtime.message_search_index()
        assert service.root == root
        assert not leftover.exists()                                        # before the first request, not 10 s on
        assert in_flight.exists()                                           # this process's own build is not touched
        assert gate_held == [False]                                         # zero-writing a file never holds the gate
    finally:
        runtime._sweeper_stop.set()
        search_index._built(in_flight)
        in_flight.unlink(missing_ok=True)


def test_a_caller_that_holds_the_write_gate_does_not_shred_under_it(many, monkeypatch):  # noqa: F811
    """The gate is re-entrant, and some callers ask for the index service while they hold it. The shred then runs
    on a thread of its own: the service comes back at once and the file still goes, never under the gate."""
    from topos.permissions_v2 import search_index
    from topos.permissions_v2.runtime import Runtime
    from topos.storage.db.write_gate import with_db_write

    node, _rebuilds = many
    root = node.index.root
    leftover = root / ".build-8899aabbccddeeff.db"
    leftover.write_bytes(b"term bags in plain text")
    runtime = object.__new__(Runtime)
    runtime.pid = __import__("os").getpid()
    runtime.protocol = node.protocol
    runtime._message_search_index = None
    runtime._sweeper = None
    runtime._sweeper_stop = threading.Event()
    runtime._refresh = None
    monkeypatch.setattr(runtime, "evidence_reviews",
                        lambda require_existing=True: SimpleNamespace(resolver=node.index.resolver,
                                                                      reviews=node.index.reviews))
    shredding = threading.Event()
    seen: list = []
    real_shred = search_index.shred_orphan_builds

    def shred(found_root):
        seen.append((threading.current_thread().name, db_write_lock()._is_owned()))
        shredding.set()
        return real_shred(found_root)

    monkeypatch.setattr(search_index, "shred_orphan_builds", shred)
    caller = threading.current_thread().name
    try:
        with with_db_write():
            assert runtime.message_search_index().root == root              # handed out without waiting for it
            assert shredding.wait(5)
        deadline = __import__("time").monotonic() + 5
        while leftover.exists() and __import__("time").monotonic() < deadline:
            __import__("time").sleep(0.01)
        assert not leftover.exists()
        assert len(seen) == 1 and seen[0][0] != caller and seen[0][1] is False
    finally:
        runtime._sweeper_stop.set()
