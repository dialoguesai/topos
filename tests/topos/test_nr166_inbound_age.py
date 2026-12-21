"""NR166 R3a: a share-door request that waited past the control plane's patience is not handled.

The control plane waits a fixed time for the node's answer to a share search (25 s) or an own-AI ask (10 s), then
tells the asker to try again. A request still waiting for a handler slot after that has nobody left to answer, but
until now the node did the work anyway: a search held the write gate for seconds, an ask started a model job, and
each made the next request later still. On 13 Oct requests were served 28 to 77 s after they arrived.

At the moment a handler slot comes free, a request of one of the four share-door types that is older than its
type's bound is answered with the busy reply the queue already gives when it is full, and is not handled. One whose
connection closed while it waited is dropped: the control plane failed it when the socket closed, and a reply is
never sent on a newer connection.

Pinned here: aged requests are not handled and fresh ones are; every other type is handled however old (a consent
write, a protocol command, an owner's read); a reply never goes to another connection; inside the bound nothing
changes; the counts are right and the one log line names no request.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re

import pytest

import topos.control_plane_client as control_plane_client
from topos.control_plane_client import INBOUND_AGE_BOUND_SECONDS, INBOUND_GONE_READ_TYPES, ControlPlaneClient
from topos.permissions_v2 import answer_transport, search_transport

SEARCH, BATCH = "permissions_v2_message_search", "permissions_v2_message_search_batch"
SUBMIT, FETCH = "permissions_v2_answer_submit", "permissions_v2_answer_fetch"
#: Types that must be applied or answered however long they waited: none of them is in the table.
NEVER_AGED = ("permissions_v2_mutate", "permissions_v2_bind", "permissions_v2_identity_command",
              "permissions_v2_ingest_snapshot", "permissions_v2_evidence_review_record",
              "permissions_v2_evidence_review_revoke", "permissions_v2_evidence_opt_out",
              "permissions_v2_evidence_opt_in", "permissions_v2_projection_review_record",
              "permissions_v2_projection_review_revoke", "permissions_v2_message_review",
              "permissions_v2_share_counts", "get_table_rows", "store_message", "query")
LINE = re.compile(r"control_plane_inbound_shed window_s=\d+ aged=(\d+) gone=(\d+) oldest_s=(\d+\.\d) "
                  r"aged_search=(\d+) aged_search_batch=(\d+) aged_answer_submit=(\d+) aged_answer_fetch=(\d+) "
                  r"gone_search=(\d+) gone_search_batch=(\d+) gone_answer_submit=(\d+) gone_answer_fetch=(\d+) "
                  r"gone_read=(\d+)")


class Socket:
    def __init__(self):
        self.sent = []

    async def send(self, message):
        self.sent.append(json.loads(message))


class Node:
    """A client with one handler slot, a share door that records what it was asked, and an app handler that can
    be held."""

    def __init__(self, monkeypatch, *, slots: int = 1):
        self.handled, self.hold = [], asyncio.Event()

        async def app_handler(message):
            if message["type"] == "holds_the_slot":
                await self.hold.wait()
            self.handled.append(message["id"])
            return {"id": message["id"], "status": "ok"}

        async def door(ws, message):
            self.handled.append(message["id"])
            await ws.send(json.dumps({"id": message["id"], "type": message["type"], "status": "ok"}))

        monkeypatch.setattr(search_transport, "dispatch_message_search", door)
        monkeypatch.setattr(search_transport, "dispatch_message_search_batch", door)
        monkeypatch.setattr(answer_transport, "dispatch_answer", door)
        self.client = ControlPlaneClient(control_plane_url="ws://127.0.0.1/ws/engine", api_key="an-invented-key",
                                         handler=app_handler, verify_ssl=False)
        # The semaphore's path: the owner lane is on by default since Wave 2 of kept questions (OFF2N), and R3a with
        # the lane on is pinned in tests/topos/test_nr183_owner_lane.py.
        self.client._owner_lane = None
        self.client._inbound_semaphore = asyncio.Semaphore(slots)
        self.socket = self.connect()

    def connect(self) -> Socket:
        self.client._ws = Socket()
        return self.client._ws

    async def receive(self, request_id: str, kind: str, socket: Socket | None = None) -> None:
        await self.client._schedule_inbound_message(socket or self.socket, {"id": request_id, "type": kind})

    async def drain(self) -> None:
        self.hold.set()
        while self.client._inbound_tasks:
            await asyncio.sleep(0.01)


def bounds(monkeypatch, seconds: float) -> None:
    monkeypatch.setattr(control_plane_client, "INBOUND_AGE_BOUND_SECONDS",
                        {kind: seconds for kind in INBOUND_AGE_BOUND_SECONDS})


def test_the_table_is_the_four_share_doors_at_the_control_planes_budgets():
    # The control plane's relay budgets as production runs them: search 25 s (its default), answers 20 s (its
    # default is 10). A bound below the control plane's sheds requests it is still waiting for.
    # Kept questions Wave 2 (R-OFF2 R2.3): the owner's away settings, a generous bound, dropped with their connection.
    assert INBOUND_AGE_BOUND_SECONDS == {SEARCH: 25.0, BATCH: 25.0, SUBMIT: 20.0, FETCH: 20.0, "put_away_config": 300.0}
    assert not set(NEVER_AGED) & set(INBOUND_AGE_BOUND_SECONDS)
    assert not set(INBOUND_AGE_BOUND_SECONDS) & control_plane_client._FAST_INBOUND_MESSAGE_TYPES
    assert "ping" not in INBOUND_AGE_BOUND_SECONDS


@pytest.mark.asyncio
async def test_a_request_that_waited_past_its_bound_is_answered_busy_and_not_handled(monkeypatch):
    bounds(monkeypatch, 0.15)
    node = Node(monkeypatch)
    await node.receive("held", "holds_the_slot")
    for request_id, kind in (("s-1", SEARCH), ("b-1", BATCH), ("a-1", SUBMIT), ("f-1", FETCH)):
        await node.receive(request_id, kind)
    await asyncio.sleep(0.3)                      # all four wait for the slot, past the bound
    node.hold.set()
    await asyncio.sleep(0.05)
    await node.receive("s-2", SEARCH)             # arrives once the slot is free: handled
    await node.drain()
    assert node.handled == ["held", "s-2"]
    replies = {reply["id"]: reply for reply in node.socket.sent}
    for request_id, kind in (("s-1", SEARCH), ("b-1", BATCH), ("a-1", SUBMIT), ("f-1", FETCH)):
        assert replies[request_id] == {"id": request_id, "type": kind, "status": "error",
                                       "error": "Engine is busy. Retry shortly.", "error_code": "engine_busy",
                                       "retry_after_seconds": 30}
    assert replies["s-2"]["status"] == "ok"
    assert [reply["id"] for reply in node.socket.sent].count("s-1") == 1          # once
    assert node.client.inbound_shed_counts() == {
        ("aged", SEARCH): 1, ("aged", BATCH): 1, ("aged", SUBMIT): 1, ("aged", FETCH): 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", NEVER_AGED)
async def test_every_other_type_is_handled_however_long_it_waited(kind, monkeypatch):
    bounds(monkeypatch, 0.05)
    node = Node(monkeypatch)
    await node.receive("held", "holds_the_slot")
    await node.receive("late", kind)
    await asyncio.sleep(0.2)
    await node.drain()
    assert node.handled == ["held", "late"]
    assert {reply["id"]: reply["status"] for reply in node.socket.sent} == {"held": "ok", "late": "ok"}
    assert node.client.inbound_shed_counts() == {}


@pytest.mark.asyncio
async def test_inside_the_bound_nothing_changes(monkeypatch):
    node = Node(monkeypatch)                      # the real bounds: 25 s and 20 s
    await node.receive("held", "holds_the_slot")
    for request_id, kind in (("s-1", SEARCH), ("b-1", BATCH), ("a-1", SUBMIT), ("f-1", FETCH)):
        await node.receive(request_id, kind)
    await asyncio.sleep(0.1)
    await node.drain()
    assert node.handled == ["held", "s-1", "b-1", "a-1", "f-1"]
    assert all(reply["status"] == "ok" for reply in node.socket.sent) and len(node.socket.sent) == 5
    assert node.client.inbound_shed_counts() == {}


@pytest.mark.asyncio
async def test_a_request_whose_connection_closed_is_dropped_and_no_reply_goes_to_the_new_one(monkeypatch):
    node = Node(monkeypatch)                      # the real bounds: nothing here is old
    first = node.socket
    await node.receive("held", "holds_the_slot")
    await node.receive("s-1", SEARCH)
    await node.receive("a-1", SUBMIT)
    await node.receive("m-1", "permissions_v2_mutate")     # a protocol command: applied whatever its socket did
    second = node.connect()                       # the first connection is gone; the client has a new one
    await node.receive("s-2", SEARCH, second)
    await node.drain()
    assert node.handled == ["held", "m-1", "s-2"]
    assert [reply["id"] for reply in second.sent] == ["s-2"]                 # nothing of the first connection's
    assert sorted(reply["id"] for reply in first.sent) == ["held", "m-1"]    # as before: sent where it came from
    assert node.client.inbound_shed_counts() == {("gone", SEARCH): 1, ("gone", SUBMIT): 1}


@pytest.mark.asyncio
async def test_one_line_a_window_with_counts_by_type_and_no_request_named(monkeypatch, caplog):
    bounds(monkeypatch, 0.1)
    monkeypatch.setattr(control_plane_client, "INBOUND_SHED_LOG_SECONDS", 0.3)     # a minute, in the node
    node = Node(monkeypatch)

    def written() -> list:
        return [record.getMessage() for record in caplog.records
                if "control_plane_inbound_shed" in record.getMessage()]

    with caplog.at_level(logging.INFO, logger="topos.control_plane_client"):
        await node.receive("held", "holds_the_slot")
        await node.receive("an-id-no-line-may-carry", SEARCH)
        await node.receive("another-id", FETCH)
        await asyncio.sleep(0.25)
        await node.drain()                        # both are shed now; their window has just begun
        assert written() == []
        await node.receive("s-3", SEARCH)         # handled, inside the window
        await node.drain()
        await asyncio.sleep(0.45)
        [line] = written()                        # one line, when the window ended, for everything in it
        match = LINE.fullmatch(line)
        assert match, line
        aged, gone, oldest, *by_type = match.groups()
        assert (int(aged), int(gone)) == (2, 0) and float(oldest) >= 0.2
        assert [int(count) for count in by_type] == [1, 0, 0, 1, 0, 0, 0, 0, 0]
        assert "an-id-no-line-may-carry" not in line and "another-id" not in line
        # Nothing shed since: no line, however long.
        await node.receive("s-4", SEARCH)
        await node.drain()
        await asyncio.sleep(0.45)
        assert len(written()) == 1
    assert node.handled == ["held", "s-3", "s-4"]
    assert node.client.inbound_shed_counts() == {("aged", SEARCH): 1, ("aged", FETCH): 1}       # the totals stay


@pytest.mark.asyncio
async def test_a_batch_past_its_own_respond_by_is_not_handled_even_inside_the_bound(monkeypatch):
    """The batch frame says when the control plane stops waiting. Earlier than the bound: that is the deadline."""
    import time

    node = Node(monkeypatch)                      # the real bounds
    now_ms = int(time.time() * 1000)
    await node.receive("held", "holds_the_slot")
    for request_id, respond_by in (("gone-by", now_ms + 100), ("in-time", now_ms + 60_000), ("not-a-time", "soon"),
                                   ("no-payload", None)):
        payload = {"items": [], "respond_by": respond_by} if respond_by is not None else None
        await node.client._schedule_inbound_message(
            node.socket, {"id": request_id, "type": BATCH, **({"payload": payload} if payload else {})})
    await node.receive("a-search", SEARCH)        # a single search has no respond_by: only its bound
    await asyncio.sleep(0.3)
    await node.drain()
    assert node.handled == ["held", "in-time", "not-a-time", "no-payload", "a-search"]
    replies = {reply["id"]: reply for reply in node.socket.sent}
    assert replies["gone-by"]["error_code"] == "engine_busy"
    assert node.client.inbound_shed_counts() == {("aged", BATCH): 1}


# --- 27 Oct 2026: a read whose connection closed is dropped too ---------------------------------------------------

#: Writes and protocol commands that are applied however late they are reached, their socket closed or not; and
#: the types added after the list was drawn up (a write and three reads), which stay out of it until someone reads
#: their handlers for this purpose.
APPLIED_WHEN_GONE = ("permissions_v2_mutate", "permissions_v2_bind", "permissions_v2_identity_command",
                     "store_message", "llm_integrations_storage", "upsert_home_chat_session", "query",
                     "truth_own_claim_label", "pack_facts", "message_context", "messenger_rating_candidates")


def test_the_list_is_closed_at_the_twelve_reads_that_were_measured():
    # A type joins by a change to this test as well as the list: its handler read first (no write the caller asked
    # for, the same answer when asked again). A new handler is never in it by default.
    assert INBOUND_GONE_READ_TYPES == {
        "list_database_tables", "get_table_rows", "list_jsonl_files",
        "get_sources", "get_sources_overview", "get_source_install_status", "get_disk_status",
        "permissions_v2_status", "permissions_v2_share_catalog", "permissions_v2_share_counts",
        "signal_data_health", "truth_weekly_stats"}


def test_the_reads_dropped_when_gone_are_registered_reads_and_none_is_aged_or_fast():
    from topos.core.handlers.registry import HANDLERS
    import topos.core.handlers  # noqa: F401  (registers every handler)

    assert INBOUND_GONE_READ_TYPES <= set(HANDLERS)
    assert not INBOUND_GONE_READ_TYPES & set(INBOUND_AGE_BOUND_SECONDS)
    assert not INBOUND_GONE_READ_TYPES & control_plane_client._FAST_INBOUND_MESSAGE_TYPES
    assert not INBOUND_GONE_READ_TYPES & set(APPLIED_WHEN_GONE)
    assert set(APPLIED_WHEN_GONE) <= set(HANDLERS)            # each is a type this node handles today, not a typo
    assert not set(APPLIED_WHEN_GONE) & control_plane_client._FAST_INBOUND_MESSAGE_TYPES


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(INBOUND_GONE_READ_TYPES))
async def test_a_read_whose_connection_closed_while_it_waited_is_dropped_with_no_reply_anywhere(kind, monkeypatch):
    node = Node(monkeypatch)
    first = node.socket
    await node.receive("held", "holds_the_slot")
    await node.receive("r-1", kind)
    second = node.connect()                       # the laptop slept; the wake found the socket dead and made another
    await node.receive("r-2", kind, second)       # asked again on the new connection: handled there
    await node.drain()
    assert node.handled == ["held", "r-2"]
    assert [reply["id"] for reply in first.sent] == ["held"]
    assert [reply["id"] for reply in second.sent] == ["r-2"]
    assert node.client.inbound_shed_counts() == {("gone", kind): 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", APPLIED_WHEN_GONE)
async def test_a_write_whose_connection_closed_is_still_applied(kind, monkeypatch):
    node = Node(monkeypatch)
    first = node.socket
    await node.receive("held", "holds_the_slot")
    await node.receive("w-1", kind)
    node.connect()
    await node.drain()
    assert node.handled == ["held", "w-1"]
    assert sorted(reply["id"] for reply in first.sent) == ["held", "w-1"]   # as before: sent where it came from
    assert node.client.inbound_shed_counts() == {}


@pytest.mark.asyncio
async def test_a_read_a_write_and_a_command_behind_one_slot_only_the_read_is_dropped(monkeypatch):
    # The three in the same position: queued behind one held slot, on the socket that then closed. With more slots
    # than one too, so the rule is the type's and not the order's.
    for slots in (1, 3):
        node = Node(monkeypatch, slots=slots)
        first = node.socket
        for held in range(slots):
            await node.receive(f"held-{held}", "holds_the_slot")
        await node.receive("read", "get_table_rows")
        await node.receive("write", "store_message")
        await node.receive("command", "permissions_v2_bind")
        node.connect()
        await node.drain()
        ran = {f"held-{held}" for held in range(slots)} | {"write", "command"}
        assert set(node.handled) == ran and len(node.handled) == len(ran)                 # each once; never the read
        assert {reply["id"] for reply in first.sent} == ran                               # sent where they came from
        assert node.client.inbound_shed_counts() == {("gone", "get_table_rows"): 1}


@pytest.mark.asyncio
async def test_a_read_on_a_live_connection_is_handled_however_long_it_waited(monkeypatch):
    bounds(monkeypatch, 0.05)
    node = Node(monkeypatch)
    await node.receive("held", "holds_the_slot")
    await node.receive("late", "truth_weekly_stats")
    await asyncio.sleep(0.2)
    await node.drain()
    assert node.handled == ["held", "late"] and node.client.inbound_shed_counts() == {}


@pytest.mark.asyncio
async def test_the_line_counts_the_dropped_reads(monkeypatch, caplog):
    monkeypatch.setattr(control_plane_client, "INBOUND_SHED_LOG_SECONDS", 0.1)
    node = Node(monkeypatch)
    with caplog.at_level(logging.INFO, logger="topos.control_plane_client"):
        await node.receive("held", "holds_the_slot")
        await node.receive("r-1", "get_table_rows")
        await node.receive("r-2", "truth_weekly_stats")
        await node.receive("s-1", SEARCH)
        node.connect()
        await node.drain()
        await asyncio.sleep(0.2)
    [line] = [record.getMessage() for record in caplog.records
              if "control_plane_inbound_shed" in record.getMessage()]
    match = LINE.fullmatch(line)
    assert match, line
    aged, gone, *_rest = match.groups()
    assert (int(aged), int(gone), int(match.group(8)), int(match.group(12))) == (0, 3, 1, 2)
    assert "r-1" not in line and "truth_weekly_stats" not in line
