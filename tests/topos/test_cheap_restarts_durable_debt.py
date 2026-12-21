"""Durable index debt (``TOPOS_INDEX_DEBT_DURABLE``): a build the refresh loop owes survives the process.

Two kinds of owed build lived only in the loop's memory. A build queued because the browsing interests moved was
asked for after the new interests had been stored, and one queued because the facts moved was asked for just
before the new fact digest was kept. A process that exited before the build ran found nothing to ask for at its
next start, and the share went on serving what it held, without what was new. A node that sleeps when idle exits
many times a day.

With the setting on, what the loop owes is written to its state file as it is queued (share id -> cause words) and
queued again at the first observation after a start. Off, the loop and its file are exactly as before.

Ten in-process shares over one invented corpus, the fixture of ``tests/permissions_v2/test_n3_many_shares.py``.
"""
from __future__ import annotations

import json
from typing import get_args

from tests.permissions_v2.test_n3_many_shares import SHARES, many, spy_builds  # noqa: F401
from topos.permissions_v2.refresh_loop import (DEBT_ENV, STATE_FILE, CauseClass, RefreshLoop, RefreshSettings,
                                               protection_sync)


def loop_for(node, *, durable: bool, **options) -> RefreshLoop:
    settings = RefreshSettings(restore=True, debounce=0, min_interval=0, max_defer=0, backoff=10, max_backoff=40,
                               max_attempts=3, full_hours=None, durable_debt=durable)
    return RefreshLoop(ledger=node.ledger, root=node.index.root, index=lambda: node.index, worker=None,
                       settings=settings, clock=lambda: node.now[0], sync_protection=protection_sync(node.protocol),
                       **options)


def stored(node) -> dict:
    return json.loads((node.index.root / STATE_FILE).read_text("utf-8"))


def queue_both(loop, node) -> None:
    """The loop's own two requests, for the shares a test names (the fixture's shares sign neither family)."""
    loop._interest_grants = lambda now: [SHARES[2]]
    loop._fact_grants = lambda now: [SHARES[4]]
    assert loop._request_interest_rebuilds(node.now[0]) == 1
    assert loop._request_fact_rebuilds(node.now[0]) == 1


def test_the_setting_is_off_by_default_and_needs_the_restore(monkeypatch):
    monkeypatch.setenv("TOPOS_PERMISSIONS_V2_INDEX_RESTORE_ENABLED", "true")
    monkeypatch.delenv(DEBT_ENV, raising=False)
    assert RefreshSettings.from_env().durable_debt is False
    monkeypatch.setenv(DEBT_ENV, "on")
    assert RefreshSettings.from_env().durable_debt is True
    monkeypatch.setenv("TOPOS_PERMISSIONS_V2_INDEX_RESTORE_ENABLED", "false")
    assert RefreshSettings.from_env().durable_debt is False      # nothing to owe without the restore


def test_builds_owed_when_the_process_dies_are_run_once_after_the_next_start(many, monkeypatch):  # noqa: F811
    node, _rebuilds = many
    before = loop_for(node, durable=True)
    before.observe(node.index)
    queue_both(before, node)
    assert stored(node)["owed"] == {SHARES[2]: ["interest_changed"], SHARES[4]: ["facts_changed"]}
    del before                                                    # killed: neither build ran

    after = loop_for(node, durable=True)
    built = spy_builds(monkeypatch)
    after.observe(node.index)                                     # the first observation after the start
    assert {grant: entry["causes"] for grant, entry in after._pending.items()} == {
        SHARES[2]: {"interest_changed"}, SHARES[4]: {"facts_changed"}}
    receipt = after.run_pending()
    assert sorted(built) == [SHARES[2], SHARES[4]]
    assert sorted(receipt.cause_classes) == ["facts_changed", "interest_changed"]
    assert {grant.state for grant in receipt.grants} == {"ready"}
    assert stored(node)["owed"] is None                           # paid: nothing owed, nothing asked for again
    again = loop_for(node, durable=True)
    again.observe(node.index)
    assert not again._pending and after.run_pending() is None and sorted(built) == [SHARES[2], SHARES[4]]


def test_off_the_same_death_loses_both_builds_and_the_file_has_no_new_key(many, monkeypatch):  # noqa: F811
    node, _rebuilds = many
    before = loop_for(node, durable=False)
    before.observe(node.index)
    queue_both(before, node)
    assert "owed" not in stored(node) and "interest_run_open" not in stored(node)
    after = loop_for(node, durable=False)
    after.observe(node.index)
    assert not after._pending                                     # today's behaviour, unchanged


def test_the_file_holds_share_ids_and_cause_words_and_nothing_else_new(many):  # noqa: F811
    node, _rebuilds = many
    off = loop_for(node, durable=False)
    off.observe(node.index)
    keys_before = set(stored(node))
    loop = loop_for(node, durable=True)
    loop.observe(node.index)
    queue_both(loop, node)
    state = stored(node)
    assert set(state) - keys_before == {"owed", "interest_run_open"}
    assert state["interest_run_open"] is None
    words = set(get_args(CauseClass))
    assert all(grant in SHARES and causes and set(causes) <= words for grant, causes in state["owed"].items())


def test_a_fact_move_is_owed_before_the_new_digest_that_would_hide_it_is_kept(many, monkeypatch):  # noqa: F811
    node, _rebuilds = many
    settings_with_facts = RefreshSettings(restore=True, debounce=0, min_interval=0, max_defer=0, backoff=10,
                                          max_backoff=40, max_attempts=3, full_hours=None, facts=True,
                                          durable_debt=True)

    def loop() -> RefreshLoop:
        made = RefreshLoop(ledger=node.ledger, root=node.index.root, index=lambda: node.index, worker=None,
                           settings=settings_with_facts, clock=lambda: node.now[0])
        made._fact_grants = lambda now: [SHARES[4]]
        return made

    digests = iter(["digest-one", "digest-two", "digest-two"])
    monkeypatch.setattr(RefreshLoop, "_fact_digest", staticmethod(lambda service: next(digests)))
    first = loop()
    first.observe(node.index)                                     # records digest-one; nothing moved yet
    assert not first._pending
    first.observe(node.index)                                     # digest-two: the facts moved
    assert first._pending[SHARES[4]]["causes"] == {"facts_changed"}
    state = stored(node)
    assert state["fact_digest"] is not None and state["owed"] == {SHARES[4]: ["facts_changed"]}
    restarted = loop()
    restarted.observe(node.index)                                 # the digest compares equal now...
    assert restarted._pending[SHARES[4]]["causes"] == {"facts_changed"}   # ...and the build is still owed


def test_a_process_that_dies_inside_an_interest_refresh_asks_for_its_builds_at_the_next_start(many):  # noqa: F811
    node, _rebuilds = many
    before = loop_for(node, durable=True)
    before.observe(node.index)
    before._mark_interest_run(True)                               # about to store what it finds...
    assert stored(node)["interest_run_open"] is True              # ...and killed before it asked for any build
    after = loop_for(node, durable=True)
    after._interest_grants = lambda now: [SHARES[7]]
    after.observe(node.index)
    assert after._pending[SHARES[7]]["causes"] == {"interest_changed"}
    state = stored(node)
    assert state["interest_run_open"] is None and state["owed"] == {SHARES[7]: ["interest_changed"]}


def test_a_refresh_that_ran_to_its_end_leaves_nothing_open(many):  # noqa: F811
    node, _rebuilds = many
    loop = loop_for(node, durable=True)
    loop.observe(node.index)
    loop._mark_interest_run(True)
    loop._mark_interest_run(False)
    assert stored(node)["interest_run_open"] is None
    after = loop_for(node, durable=True)
    after._interest_grants = lambda now: [SHARES[7]]
    after.observe(node.index)
    assert not after._pending


def test_a_share_that_ended_while_the_node_was_down_is_not_queued_again(many):  # noqa: F811
    node, _rebuilds = many
    loop = loop_for(node, durable=True)
    loop.observe(node.index)
    state = loop._load_state()
    state["owed"] = {"share-that-ended": ["interest_changed"], SHARES[1]: ["facts_changed"]}
    loop._save_state()
    after = loop_for(node, durable=True)
    after.observe(node.index)
    assert set(after._pending) == {SHARES[1]}
    assert stored(node)["owed"] == {SHARES[1]: ["facts_changed"]}


def test_a_file_whose_owed_is_not_ids_and_cause_words_is_read_as_owing_nothing(many):  # noqa: F811
    node, _rebuilds = many
    loop = loop_for(node, durable=True)
    loop.observe(node.index)
    path = node.index.root / STATE_FILE
    for bad in ({SHARES[1]: ["a free-text reason"]}, {SHARES[1]: []}, {SHARES[1]: "facts_changed"}, ["x"], "x"):
        state = json.loads(path.read_text("utf-8"))
        state["owed"] = bad
        path.write_text(json.dumps(state), "utf-8")
        after = loop_for(node, durable=True)
        after.observe(node.index)
        assert not after._pending, bad
