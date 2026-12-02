"""Idle sleep, the node's side of slice 1d (PRD_TOPOS_ASLEEP_STATE §4.3): the node asks, the control plane decides.

Off by default. With ``TOPOS_IDLE_SLEEP_SECONDS`` above 0, a node with no work in hand for that long sends
``engine_sleep_request`` and acts on the ``engine_sleep_decision`` that carries the same id. These tests pin:

- the settings' defaults (off, ``exit``) and that an off node starts nothing and asks nothing;
- what counts as activity: work in hand, never a request that came and went. The control plane reads every node on
  a timer (its routine scheduler every 60 s, the open app's health probe), and a clock those reads reset would never
  run out;
- the request's and the goodbye's exact shapes, which the control plane's side is written against;
- ``stay``, no answer, a decision for another id, work arriving between the request and the decision;
- both actions: ``exit`` (the node's own clean stop, once, with no second goodbye and no reconnect on the way down)
  and ``disconnect`` (closed until a local request or local work, then connected again at once).

Most tests drive one check at a time on a clock they hold. The end-to-end ones run the real client loop against a
scripted socket; ``test_asleep_real_socket.py`` does the same over a real websocket.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import uuid
from types import SimpleNamespace

import pytest

import topos.control_plane_client as control_plane_client
from topos import idle_sleep
from topos.control_plane_client import ControlPlaneClient
from tests.topos.test_asleep_goodbye import _Reconnecting, _assert_goodbye, _frames
from tests.topos.test_control_plane_client import FakeWebSocket, _reap_client_thread, _until

IDLE = 600
NOTHING_IN_HAND = idle_sleep.LocalWork(owner_idle_seconds=10**6)


class _Clock:
    def __init__(self):
        self.now = 5000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _idle_client(monkeypatch, *, seconds: float = IDLE, action: str = "exit", handler=None, clock=None):
    """A client with idle sleep on, reading its work and its next routine from ``state`` (what a test changes)."""
    monkeypatch.setattr(idle_sleep, "seconds", lambda: seconds)
    monkeypatch.setattr(idle_sleep, "action", lambda: action)

    async def nothing(_message):
        return None

    client = ControlPlaneClient(control_plane_url="wss://cp.example/ws/engine", api_key="test-key",
                                handler=handler or nothing, verify_ssl=True)
    state = SimpleNamespace(work=NOTHING_IN_HAND, routine=None, routine_reads=0)

    def local_work():
        if isinstance(state.work, Exception):
            raise state.work
        return state.work

    async def next_routine_due_at():
        state.routine_reads += 1
        if isinstance(state.routine, Exception):
            raise state.routine
        return state.routine

    client.local_work = local_work
    client.next_routine_due_at = next_routine_due_at
    if clock is not None:
        client._monotonic = clock
        client._idle_timer = idle_sleep.IdleTimer(seconds, now=clock.now)
    return client, state


def _unit(monkeypatch, **options):
    """A connected client that is never run: each test calls ``_idle_check`` itself, on its own clock."""
    clock = _Clock()
    client, state = _idle_client(monkeypatch, clock=clock, **options)
    client._ws = ws = FakeWebSocket([])
    return client, state, clock, ws


def _requests(ws) -> list[dict]:
    return _frames(ws, "engine_sleep_request")


def _decision(request_id, decision="sleep", **payload) -> dict:
    return {"id": request_id, "type": "engine_sleep_decision",
            "payload": {"decision": decision, "retry_after_seconds": 0, "why": "test", **payload}}


async def _idle_then_ask(client, clock, ws) -> dict:
    clock.advance(IDLE)
    await client._idle_check()
    assert len(_requests(ws)) == 1, ws.sent
    return _requests(ws)[0]


# -- the settings ---------------------------------------------------------------------------------------------------

def test_idle_sleep_is_off_by_default_and_its_action_is_exit(monkeypatch):
    from topos.config.settings import Settings

    monkeypatch.setenv("TOPOS_KEY", "test-key")
    monkeypatch.delenv("TOPOS_IDLE_SLEEP_SECONDS", raising=False)
    monkeypatch.delenv("TOPOS_IDLE_SLEEP_ACTION", raising=False)
    defaults = Settings(_env_file=None)
    assert defaults.topos_idle_sleep_seconds == 0
    assert defaults.topos_idle_sleep_action == "exit"
    monkeypatch.setenv("TOPOS_IDLE_SLEEP_SECONDS", "900")
    monkeypatch.setenv("TOPOS_IDLE_SLEEP_ACTION", "disconnect")
    hosted = Settings(_env_file=None)
    assert (hosted.topos_idle_sleep_seconds, hosted.topos_idle_sleep_action) == (900, "disconnect")


@pytest.mark.parametrize("raw_seconds, raw_action, expected", [
    (0, "exit", (0, "exit")),
    (900, " Disconnect ", (900, "disconnect")),
    (-5, "hibernate", (0, "exit")),    # a negative number is off; an action this node does not know is exit
    (120, "", (120, "exit")),
])
def test_the_settings_are_read_leniently(monkeypatch, raw_seconds, raw_action, expected):
    from topos.config import settings as settings_module

    monkeypatch.setattr(settings_module.settings, "topos_idle_sleep_seconds", raw_seconds, raising=False)
    monkeypatch.setattr(settings_module.settings, "topos_idle_sleep_action", raw_action, raising=False)
    assert (idle_sleep.seconds(), idle_sleep.action()) == expected


@pytest.mark.asyncio
async def test_off_starts_no_check_and_asks_nothing(monkeypatch):
    """The default. No idle task, no request, however long nothing happens; the only new frame is the goodbye."""
    monkeypatch.setattr(idle_sleep, "seconds", lambda: 0)
    connect = _Reconnecting()
    monkeypatch.setattr(control_plane_client, "connect", connect)

    async def nothing(_message):
        return None

    client = ControlPlaneClient(control_plane_url="wss://cp.example/ws/engine", api_key="k", handler=nothing)
    client.local_work = lambda: (_ for _ in ()).throw(AssertionError("idle sleep is off: nothing reads this"))
    assert client._idle_timer is None
    before = {task.get_name() for task in asyncio.all_tasks()}
    client._task = asyncio.create_task(client._run(), name="the-client")
    await _until(lambda: connect.sockets and client._ws is connect.sockets[0])
    await asyncio.sleep(0.2)
    assert {task.get_name() for task in asyncio.all_tasks()} - before == {"the-client"}
    await client._idle_check()   # even called by hand, an off client's check does nothing
    await client.stop()
    assert [json.loads(frame)["type"] for frame in connect.sockets[0].sent] == ["engine_goodbye"]


# -- asking ---------------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_an_idle_node_asks_once_with_the_request_the_control_plane_reads(monkeypatch):
    client, state, clock, ws = _unit(monkeypatch)
    state.routine = "2026-12-02T07:00:00+00:00"
    clock.advance(IDLE - 1)
    await client._idle_check()
    assert not ws.sent, "asked before the whole setting had passed"
    clock.advance(1.5)
    await client._idle_check()
    request = _requests(ws)[0]
    assert set(request) == {"id", "type", "payload"}                       # no status: it is not a reply
    assert str(uuid.UUID(request["id"])) == request["id"]
    assert request["payload"] == {"idle_seconds": 600.5, "jobs_running": 0, "inflight": 0,
                                  "next_routine_due_at": "2026-12-02T07:00:00+00:00"}
    assert type(request["payload"]["idle_seconds"]) is float
    clock.advance(5)
    await client._idle_check()
    assert len(ws.sent) == 1, "asked again while the first request waits for its decision"
    assert state.routine_reads == 1, "the routine is read when asking, not on every check"


@pytest.mark.parametrize("routine, expected", [
    (None, {"next_routine_due_at": None}),                 # no routine: JSON null, said
    (sqlite3.OperationalError("database is locked"), {}),  # not read: the key is left out (unknown)
])
@pytest.mark.asyncio
async def test_the_next_routine_is_null_when_there_is_none_and_left_out_when_unknown(monkeypatch, routine, expected):
    client, state, clock, ws = _unit(monkeypatch)
    state.routine = routine
    request = await _idle_then_ask(client, clock, ws)
    assert {key: value for key, value in request["payload"].items() if key == "next_routine_due_at"} == expected
    assert set(request["payload"]) == {"idle_seconds", "jobs_running", "inflight"} | set(expected)


@pytest.mark.parametrize("work", [
    idle_sleep.LocalWork(owner_idle_seconds=10**6, owner_frames=1),
    idle_sleep.LocalWork(owner_idle_seconds=10**6, answers=True),
    idle_sleep.LocalWork(owner_idle_seconds=10**6, jobs_running=1),
    idle_sleep.LocalWork(owner_idle_seconds=10**6, jobs_queued=3),
    idle_sleep.LocalWork(owner_idle_seconds=10**6, backlog_pass=True),
    idle_sleep.LocalWork(owner_idle_seconds=10**6, indexes_owed=1),
    RuntimeError("the counters cannot be read"),      # what cannot be read is never idle
], ids=["owner_frame", "answer_job", "job_running", "job_queued", "index_catch_up", "index_owed", "unreadable"])
@pytest.mark.asyncio
async def test_work_in_hand_starts_the_idle_clock_again(monkeypatch, work):
    client, state, clock, ws = _unit(monkeypatch)
    clock.advance(IDLE - 10)
    state.work = work
    await client._idle_check()
    state.work = NOTHING_IN_HAND
    clock.advance(IDLE - 1)          # far past the first deadline, short of a whole setting since the work
    await client._idle_check()
    assert not ws.sent
    clock.advance(1)
    await client._idle_check()
    assert len(_requests(ws)) == 1


@pytest.mark.asyncio
async def test_a_request_that_needs_a_handler_slot_is_work_in_hand(monkeypatch):
    gate = asyncio.Event()

    async def handler(message):
        await gate.wait()
        return {"id": message["id"], "status": "ok"}

    client, state, clock, ws = _unit(monkeypatch, handler=handler)
    await client._schedule_inbound_message(ws, {"id": "ask", "type": "get_sources"})
    clock.advance(IDLE + 5)
    await client._idle_check()
    assert not _requests(ws)
    gate.set()
    await asyncio.gather(*client._inbound_tasks)
    await asyncio.sleep(0)
    clock.advance(IDLE - 1)
    await client._idle_check()
    assert not _requests(ws), "the ask in flight did not restart the idle clock"
    clock.advance(1)
    await client._idle_check()
    assert len(_requests(ws)) == 1


@pytest.mark.asyncio
async def test_a_request_somebody_made_is_activity_even_when_it_is_over_between_two_checks(monkeypatch):
    """A search for someone the owner shares with is served in a fraction of the check interval. Sampled only
    while in flight it would never be seen, and a node in steady use by other people would be let sleep."""
    client, state, clock, ws = _unit(monkeypatch)
    for n in range(20):                                   # twenty minutes of one quick search a minute
        clock.advance(60)
        await client._schedule_inbound_message(ws, {"id": f"s-{n}", "type": "permissions_v2_message_search"})
        await asyncio.gather(*client._inbound_tasks)
        await asyncio.sleep(0)
        await client._idle_check()                        # nothing in flight at any check
        assert not _requests(ws), "a node in use was judged idle"
    clock.advance(IDLE - 1)                               # the searches stop
    await client._idle_check()
    assert not _requests(ws)
    clock.advance(1)
    await client._idle_check()
    assert len(_requests(ws)) == 1


@pytest.mark.asyncio
async def test_a_request_between_asking_and_the_decision_keeps_the_node_awake_though_it_is_already_over(monkeypatch):
    client, state, clock, ws = _unit(monkeypatch, action="disconnect")
    request = await _idle_then_ask(client, clock, ws)
    clock.advance(1)
    await client._schedule_inbound_message(ws, {"id": "quick", "type": "permissions_v2_message_search"})
    await asyncio.gather(*client._inbound_tasks)
    await asyncio.sleep(0)
    await client._schedule_inbound_message(ws, _decision(request["id"], "sleep"))
    await client._sleep_task
    assert not ws.closed and not client.asleep and not client._draining
    assert not [frame for frame in ws.sent if json.loads(frame).get("type") == "engine_goodbye"]


@pytest.mark.asyncio
async def test_the_control_planes_timer_reads_are_not_activity(monkeypatch):
    """The routine scheduler's read every minute and the open app's health probe must not keep a node awake: one
    that came and went changes nothing, and one in flight at a check only moves the ask to the next check."""
    gate = asyncio.Event()
    handled: list[str] = []

    async def handler(message):
        handled.append(message["type"])
        if message["id"] == "held":
            await gate.wait()
        return {"id": message["id"], "status": "ok", "payload": {}}

    client, state, clock, ws = _unit(monkeypatch, handler=handler)
    for n in range(12):                                   # twelve minutes of polling, each read over in a moment
        clock.advance(50)
        for kind in ("list_due_routines", "healthcheck"):
            await client._schedule_inbound_message(ws, {"id": f"{kind}-{n}", "type": kind})
        await asyncio.gather(*client._inbound_tasks)
        await asyncio.sleep(0)
        if clock.now - 5000.0 < IDLE:
            await client._idle_check()
            assert not _requests(ws)
    assert len(handled) == 24
    await client._schedule_inbound_message(ws, {"id": "held", "type": "healthcheck"})
    await asyncio.sleep(0)
    await client._idle_check()
    assert not _requests(ws), "asked with a read still in flight"
    gate.set()
    await asyncio.gather(*client._inbound_tasks)
    await asyncio.sleep(0)
    await client._idle_check()                            # the very next check: the clock was never restarted
    request = _requests(ws)[0]
    assert request["payload"]["idle_seconds"] == 600.0 and request["payload"]["inflight"] == 0


@pytest.mark.asyncio
async def test_the_owner_must_have_been_idle_for_the_whole_setting(monkeypatch):
    client, state, clock, ws = _unit(monkeypatch)
    state.work = idle_sleep.LocalWork(owner_idle_seconds=IDLE - 1)   # an owner request ended under a setting ago
    clock.advance(IDLE + 100)
    await client._idle_check()
    assert not ws.sent
    state.work = idle_sleep.LocalWork(owner_idle_seconds=IDLE)
    await client._idle_check()                                       # no second wait on top of the owner's own
    assert len(_requests(ws)) == 1


def test_local_work_reads_the_counters_the_node_already_keeps(monkeypatch, tmp_path):
    from topos.permissions_v2 import answer_gate, sharing_readiness

    sharing_readiness.reset()
    monkeypatch.setattr(answer_gate, "_owner_frames", 0)
    monkeypatch.setattr(answer_gate, "_owner_ended_at", None)
    monkeypatch.setattr(answer_gate, "_active", 0)
    try:
        idle = idle_sleep.local_work()
        assert idle.in_hand is False and idle.owner_idle_seconds >= 0
        sharing_readiness.note_queued("pipeline", {"file_ingestion": 2})
        with sharing_readiness.job_running("local_sync"):
            busy = idle_sleep.local_work()
            assert (busy.jobs_queued, busy.jobs_running, busy.in_hand) == (2, 1, True)
        answer_gate.owner_frame_began()
        assert idle_sleep.local_work().owner_frames == 1 and idle_sleep.local_work().owner_idle_seconds == 0
        answer_gate.owner_frame_ended()
        answer_gate.delta(1)
        assert idle_sleep.local_work().answers is True
        answer_gate.delta(-1)
        sharing_readiness.reset()
        sharing_readiness.backlog_pass(True)
        assert idle_sleep.local_work().backlog_pass is True
        sharing_readiness.reset()
        assert idle_sleep.local_work().in_hand is False     # the grants not known yet: nothing owed
        sharing_readiness.note_grants(tmp_path, ["grant-1"])
        owing = idle_sleep.local_work()
        assert (owing.indexes_owed, owing.in_hand) == (1, True)
        sharing_readiness.note_served(tmp_path, "grant-1")
        assert idle_sleep.local_work().in_hand is False
    finally:
        sharing_readiness.reset()


# -- the decision ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("retry_after, next_ask_after", [
    (0, IDLE),          # the idle clock starts again, so the next ask is at least the whole setting away
    (5, IDLE),
    (IDLE * 3, IDLE * 3),
    ("soon", IDLE),     # not a number: the floor
])
@pytest.mark.asyncio
async def test_stay_starts_the_clock_again_and_waits_out_retry_after(monkeypatch, retry_after, next_ask_after):
    handled: list[dict] = []

    async def handler(message):
        handled.append(message)
        return {"id": message["id"], "status": "ok"}

    client, state, clock, ws = _unit(monkeypatch, handler=handler)
    request = await _idle_then_ask(client, clock, ws)
    await client._schedule_inbound_message(ws, _decision(request["id"], "stay", retry_after_seconds=retry_after,
                                                         why="owner_active"))
    assert len(ws.sent) == 1 and not handled, "a decision is never answered and never the request handler's"
    assert client._sleep_task is None and client._ws is ws and not ws.closed
    clock.advance(next_ask_after - 1)
    await client._idle_check()
    assert len(_requests(ws)) == 1
    clock.advance(1)
    await client._idle_check()
    assert len(_requests(ws)) == 2 and _requests(ws)[1]["id"] != request["id"]


def test_retry_after_has_a_floor_and_a_ceiling():
    assert idle_sleep.retry_after(None) == idle_sleep.retry_after(-3) == idle_sleep.STAY_FLOOR_SECONDS == 30
    assert idle_sleep.retry_after(45) == 45
    assert idle_sleep.retry_after(10**9) == idle_sleep.STAY_CEILING_SECONDS


@pytest.mark.asyncio
async def test_a_short_setting_still_waits_out_the_stay_floor(monkeypatch):
    client, state, clock, ws = _unit(monkeypatch, seconds=10)
    clock.advance(10)
    await client._idle_check()
    await client._schedule_inbound_message(ws, _decision(_requests(ws)[0]["id"], "stay", retry_after_seconds=0))
    clock.advance(29)
    await client._idle_check()
    assert len(_requests(ws)) == 1
    clock.advance(1)
    await client._idle_check()
    assert len(_requests(ws)) == 2


@pytest.mark.asyncio
async def test_no_decision_within_fifteen_seconds_is_stay(monkeypatch, caplog):
    """A control plane from before the handshake drops the request without a word."""
    client, state, clock, ws = _unit(monkeypatch)
    request = await _idle_then_ask(client, clock, ws)
    clock.advance(idle_sleep.DECISION_SECONDS - 1)
    await client._idle_check()
    assert client._idle_timer.request_id == request["id"]
    clock.advance(1)
    with caplog.at_level(logging.INFO, logger="topos.control_plane_client"):
        await client._idle_check()
    assert client._idle_timer.request_id is None
    assert any("no decision" in record.getMessage() for record in caplog.records)
    # A decision for it that comes after all is for no request, and the next ask is a whole setting away.
    await client._schedule_inbound_message(ws, _decision(request["id"], "sleep"))
    assert client._sleep_task is None and not ws.closed
    clock.advance(IDLE - 1)
    await client._idle_check()
    assert len(_requests(ws)) == 1
    clock.advance(1)
    await client._idle_check()
    assert len(_requests(ws)) == 2


@pytest.mark.parametrize("frame_id", ["some-other-id", None, 7])
@pytest.mark.asyncio
async def test_a_decision_with_another_id_is_ignored(monkeypatch, frame_id):
    handled: list[dict] = []

    async def handler(message):
        handled.append(message)
        return {"id": message.get("id"), "status": "ok"}

    client, state, clock, ws = _unit(monkeypatch, handler=handler)
    request = await _idle_then_ask(client, clock, ws)
    await client._schedule_inbound_message(ws, _decision(frame_id, "sleep"))
    assert client._sleep_task is None and not ws.closed and len(ws.sent) == 1 and not handled
    assert client._idle_timer.request_id == request["id"], "the real request no longer waits for its decision"


@pytest.mark.asyncio
async def test_a_decision_is_swallowed_with_idle_sleep_off_and_while_stopping(monkeypatch):
    """Never the generic handler's and never answered: not by a node with idle sleep off, and not by a stop's
    refusal of new asks, which answers every other frame that has an id."""
    handled: list[dict] = []

    async def handler(message):
        handled.append(message)
        return {"id": message.get("id"), "status": "ok"}

    monkeypatch.setattr(idle_sleep, "seconds", lambda: 0)
    client = ControlPlaneClient(control_plane_url="wss://cp.example/ws/engine", api_key="k", handler=handler)
    ws = FakeWebSocket([])
    await client._schedule_inbound_message(ws, _decision("unasked", "sleep"))
    client._draining = True
    await client._schedule_inbound_message(ws, _decision("unasked", "sleep"))
    assert not ws.sent and not handled and not client._inbound_tasks


# -- sleep: the look before leaving ---------------------------------------------------------------------------------

@pytest.mark.parametrize("arrived", ["slot_ask", "owner_request", "job"])
@pytest.mark.asyncio
async def test_work_that_arrived_before_the_decision_keeps_the_node_awake(monkeypatch, arrived, caplog):
    gate = asyncio.Event()

    async def handler(message):
        await gate.wait()
        return {"id": message["id"], "status": "ok"}

    exits: list[str] = []
    client, state, clock, ws = _unit(monkeypatch, handler=handler)
    client.on_idle_exit = lambda: exits.append("exit")
    request = await _idle_then_ask(client, clock, ws)
    if arrived == "slot_ask":
        await client._schedule_inbound_message(ws, {"id": "ask", "type": "permissions_v2_status"})
    elif arrived == "owner_request":
        state.work = idle_sleep.LocalWork(owner_idle_seconds=2)   # came and went since the node asked
    else:
        state.work = idle_sleep.LocalWork(owner_idle_seconds=10**6, jobs_queued=1)
    with caplog.at_level(logging.INFO, logger="topos.control_plane_client"):
        await client._schedule_inbound_message(ws, _decision(request["id"], "sleep"))
        await client._sleep_task
    assert any("staying awake" in record.getMessage() for record in caplog.records)
    assert not ws.closed and not _frames(ws, "engine_goodbye") and client.asleep is False and not exits
    assert client._draining is False and not client._stop.is_set()
    gate.set()
    await asyncio.gather(*client._inbound_tasks)
    await asyncio.sleep(0)
    if arrived == "slot_ask":
        assert json.loads(ws.sent[-1])["id"] == "ask", "the ask that arrived was not served"
    state.work = NOTHING_IN_HAND
    clock.advance(IDLE - 1)
    await client._idle_check()
    assert len(_requests(ws)) == 1, "asked again before a whole idle setting had passed"


@pytest.mark.asyncio
async def test_a_timer_read_between_the_request_and_the_decision_does_not_keep_the_node_awake(monkeypatch):
    """One that came and went is nothing; one in flight when the decision comes is let finish by the drain."""
    gate = asyncio.Event()

    async def handler(message):
        if message["id"] == "held":
            await gate.wait()
        return {"id": message["id"], "status": "ok", "payload": {}}

    client, state, clock, ws = _unit(monkeypatch, action="disconnect", handler=handler)
    request = await _idle_then_ask(client, clock, ws)
    await client._schedule_inbound_message(ws, {"id": "gone", "type": "list_due_routines"})
    await asyncio.gather(*client._inbound_tasks)
    await asyncio.sleep(0)
    await client._schedule_inbound_message(ws, {"id": "held", "type": "healthcheck"})
    await client._schedule_inbound_message(ws, _decision(request["id"], "sleep"))
    await asyncio.sleep(0.05)
    assert not ws.closed and client._draining, "it did not wait for the read in flight"
    gate.set()
    await client._sleep_task
    kinds = [json.loads(frame).get("type") for frame in ws.sent]
    assert kinds[-2:] == ["healthcheck", "engine_goodbye"] and ws.closed and client.asleep


@pytest.mark.asyncio
async def test_an_ask_that_arrives_during_the_drain_is_refused_at_once(monkeypatch):
    gate = asyncio.Event()

    async def handler(message):
        await gate.wait()
        return {"id": message["id"], "status": "ok", "payload": {}}

    client, state, clock, ws = _unit(monkeypatch, action="disconnect", handler=handler)
    request = await _idle_then_ask(client, clock, ws)
    await client._schedule_inbound_message(ws, {"id": "held", "type": "healthcheck"})
    await client._schedule_inbound_message(ws, _decision(request["id"], "sleep"))
    await asyncio.sleep(0.05)
    await client._schedule_inbound_message(ws, {"id": "late", "type": "permissions_v2_message_search"})
    late = json.loads(ws.sent[-1])
    assert late == {"id": "late", "status": "error", "error": control_plane_client.STOPPING_ERROR}
    gate.set()
    await client._sleep_task
    assert client.asleep and client._draining is False   # asks are served again from the wake on


# -- sleep: the two actions, end to end -----------------------------------------------------------------------------

async def _sleep_end_to_end(monkeypatch, *, action: str, exits: list, routine=None):
    connect = _Reconnecting()
    monkeypatch.setattr(control_plane_client, "connect", connect)
    client, state = _idle_client(monkeypatch, seconds=0.2, action=action)
    state.routine = routine
    client._idle_check_seconds = 0.02
    client.on_idle_exit = lambda: exits.append(threading.current_thread().name)
    client.start()
    await _until(lambda: connect.sockets and client._ws is connect.sockets[0])
    ws = connect.sockets[0]
    await _until(lambda: _requests(ws))
    request = _requests(ws)[0]
    ws.inbox.put(json.dumps(_decision(request["id"], "sleep")))
    return client, state, connect, ws


@pytest.mark.asyncio
async def test_sleep_with_exit_leaves_once_and_cleanly(monkeypatch, caplog):
    exits: list[str] = []
    caplog.set_level(logging.INFO, logger="topos.control_plane_client")
    client, state, connect, ws = await _sleep_end_to_end(monkeypatch, action="exit", exits=exits)
    thread = client._thread
    try:
        await _until(lambda: exits)
        assert ws.closed
        frames = [json.loads(frame) for frame in ws.sent_before_close]
        assert [frame["type"] for frame in frames] == ["engine_sleep_request", "engine_goodbye"]
        _assert_goodbye(frames[-1], "idle")                          # no routine: no expect_back_by
        await _until(lambda: not thread.is_alive())
        # Before the node's stop reaches the client: nothing restarts it, and no heartbeat is queued for later.
        await client.send_message({"id": "beat", "type": "engine_heartbeat", "payload": {}})
        await client.send_message({"id": "other", "type": "usage_observation", "payload": {}})
        assert client._thread is thread and not thread.is_alive()
        assert client.get_connection_status()["outbox_depth"] == 1   # the heartbeat was dropped, the other kept
        # The node's own stop, which the exit starts (node_stop.request_exit -> client.stop).
        await client.stop()
        await asyncio.sleep(control_plane_client.BACKOFF_SLICE_SECONDS + 0.2)
    finally:
        _reap_client_thread(client, thread)
    assert exits == ["control-plane-client"], "the exit is asked for once, from the client's own thread"
    assert len(connect.sockets) == 1, "it reconnected on the way down"
    assert len(_frames(ws, "engine_goodbye")) == 1, "a second goodbye was sent"
    assert any("after the sleep request; the node exits" in record.getMessage() for record in caplog.records)
    assert client.get_connection_status()["state"] == "idle"


@pytest.mark.asyncio
async def test_sleep_with_disconnect_stays_up_closed_until_something_local_wakes_it(monkeypatch, caplog):
    exits: list[str] = []
    caplog.set_level(logging.INFO, logger="topos.control_plane_client")
    client, state, connect, ws = await _sleep_end_to_end(monkeypatch, action="disconnect", exits=exits,
                                                         routine="2026-12-02T07:00:00+00:00")
    thread = client._thread
    try:
        await _until(lambda: client.asleep and client.get_connection_status()["state"] == "asleep")
        assert ws.closed
        _assert_goodbye(json.loads(ws.sent_before_close[-1]), "idle", expect_back_by="2026-12-02T07:00:00+00:00")
        # The process stays up, off the control plane: no reconnect, no backoff, however long.
        await asyncio.sleep(control_plane_client.BACKOFF_SLICE_SECONDS + 0.4)
        assert len(connect.sockets) == 1 and thread.is_alive() and not exits
        status = client.get_connection_status()
        assert status["connected"] is False and status["state"] == "asleep"
        await client.send_message({"id": "beat", "type": "engine_heartbeat", "payload": {}})
        assert client.get_connection_status()["outbox_depth"] == 0, "a heartbeat was queued while asleep"
        # Something local: the client connects again at once, and serves asks again.
        assert client.note_local_activity("a local request") is True
        await _until(lambda: len(connect.sockets) == 2 and client._ws is connect.sockets[1],
                     timeout=control_plane_client.BACKOFF_SLICE_SECONDS + 3)
        assert client.asleep is False and client.wake("again") is False
        second = connect.sockets[1]
        second.inbox.put(json.dumps({"id": "ping-1", "type": "ping"}))
        await _until(lambda: _frames(second, "pong"))
    finally:
        await client.stop()
        _reap_client_thread(client, thread)
    assert any("disconnected" in record.getMessage() and "after the sleep request" in record.getMessage()
               for record in caplog.records)
    assert not exits


@pytest.mark.asyncio
async def test_sleep_with_exit_on_the_callers_own_loop_asks_for_the_exit_too(monkeypatch):
    """No client thread (the legacy path): the exit is asked for when ``_run`` ends."""
    connect = _Reconnecting()
    monkeypatch.setattr(control_plane_client, "connect", connect)
    client, state = _idle_client(monkeypatch, seconds=0.1, action="exit")
    client._idle_check_seconds = 0.02
    exits: list[str] = []
    client.on_idle_exit = lambda: exits.append("exit")
    client._task = asyncio.create_task(client._run())
    await _until(lambda: connect.sockets and _requests(connect.sockets[0]))
    ws = connect.sockets[0]
    ws.inbox.put(json.dumps(_decision(_requests(ws)[0]["id"], "sleep")))
    await asyncio.wait_for(client._task, timeout=5)
    assert exits == ["exit"] and ws.closed and len(connect.sockets) == 1
    await client.stop()
    assert len(_frames(ws, "engine_goodbye")) == 1


@pytest.mark.asyncio
async def test_with_nothing_wired_to_exit_the_log_says_so(monkeypatch, caplog):
    client, state, clock, ws = _unit(monkeypatch, action="exit")
    request = await _idle_then_ask(client, clock, ws)
    await client._schedule_inbound_message(ws, _decision(request["id"], "sleep"))
    await client._sleep_task
    assert ws.closed and client._stop.is_set()
    with caplog.at_level(logging.WARNING, logger="topos.control_plane_client"):
        client._fire_idle_exit()
        client._fire_idle_exit()
    assert sum("nothing is wired to exit" in record.getMessage() for record in caplog.records) == 1


# -- what wakes a `disconnect` sleeper ------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_local_work_wakes_a_node_asleep_by_its_own_idle_sleep(monkeypatch):
    client, state, clock, ws = _unit(monkeypatch, action="disconnect")
    client._ws = None
    client._asleep, client._asleep_reason = True, "idle"
    await client._idle_check()
    assert client.asleep, "woke with nothing in hand"
    state.work = idle_sleep.LocalWork(owner_idle_seconds=10**6, jobs_queued=1)   # a sync came due and was queued
    clock.advance(40)
    await client._idle_check()
    assert client.asleep is False
    assert client._idle_timer.idle_since == clock.now, "awake for a whole setting before it may ask again"
    # The machine's sleep is not the node's idle sleep: neither work in hand nor a local request ends a sleep
    # notice's hold (the machine is going down whatever is still asked of the node),
    client._asleep, client._asleep_reason = True, "system_sleep"
    await client._idle_check()
    assert client.note_local_activity("a local request") is False and client.asleep
    # and the machine waking does not end an idle sleep.
    client._asleep_reason = "idle"
    client.note_system_wake()
    assert client.asleep


@pytest.mark.asyncio
async def test_a_local_request_wakes_a_sleeper_and_supervision_reads_do_not(monkeypatch):
    from topos.core import state as core_state

    woken: list[str] = []
    reached: list[str] = []

    class Sleeper:
        asleep = True

        def note_local_activity(self, what):
            woken.append(what)
            return True

    async def app(scope, receive, send):
        reached.append(scope.get("path") or scope["type"])

    monkeypatch.setattr(core_state, "control_plane_client", Sleeper(), raising=False)
    wakes = idle_sleep.LocalRequestWakes(app)
    for path in ("/healthcheck", "/version", "/", "/v1/shell/status", "/v1/shell/system-sleep"):
        await wakes({"type": "http", "path": path}, None, None)
    await wakes({"type": "lifespan"}, None, None)
    assert not woken, "a tray's or a supervisor's timer read woke the node"
    await wakes({"type": "http", "path": "/v1/query"}, None, None)
    assert woken == ["a local request"]
    # Awake, or with no client at all (a local-only node): nothing is called, and the request goes through.
    Sleeper.asleep = False
    await wakes({"type": "http", "path": "/v1/query"}, None, None)
    monkeypatch.setattr(core_state, "control_plane_client", None, raising=False)
    await wakes({"type": "http", "path": "/v1/query"}, None, None)
    assert woken == ["a local request"] and len(reached) == 9


# -- the routine read -----------------------------------------------------------------------------------------------

def _routines(conn, rows) -> None:
    conn.execute("CREATE TABLE routines (id TEXT PRIMARY KEY, owner_user_id TEXT, engine_id TEXT, enabled INTEGER, "
                 "trigger_type TEXT, next_run_at TEXT, deleted_at TEXT, payload_json TEXT, updated_at TEXT)")
    conn.executemany("INSERT INTO routines VALUES (?, 'o', ?, ?, ?, ?, ?, '{}', '')", rows)


def test_the_earliest_scheduled_run_is_read_as_a_time_not_as_text():
    from topos.routines.store import earliest_scheduled_run_at

    conn = sqlite3.connect(":memory:")
    assert earliest_scheduled_run_at(conn) is None                   # no table yet: a node with no routine
    _routines(conn, [
        ("later", "e1", 1, "scheduled", "2026-12-03T09:00:00+00:00", None),
        # 08:30 at +02:00 is 06:30 UTC: the earliest, though its text sorts after the 07:00 row's.
        ("earliest", "e2", 1, "weekly", "2026-12-02T08:30:00+02:00", None),
        ("naive", "e1", 1, "scheduled", "2026-12-02T07:00:00", None),
        ("disabled", "e1", 0, "scheduled", "2026-12-01T00:00:00+00:00", None),
        ("deleted", "e1", 1, "scheduled", "2026-12-01T00:00:00+00:00", "2026-11-30T00:00:00+00:00"),
        ("manual", "e1", 1, "manual", "2026-12-01T00:00:00+00:00", None),
        ("unset", "e1", 1, "scheduled", None, None),
        ("garbled", "e1", 1, "scheduled", "next tuesday", None),
    ])
    assert earliest_scheduled_run_at(conn) == "2026-12-02T06:30:00+00:00"
    conn.execute("DELETE FROM routines WHERE id IN ('later', 'earliest', 'naive')")
    assert earliest_scheduled_run_at(conn) is None                   # none enabled and scheduled
    conn.execute("DROP TABLE routines")
    conn.execute("CREATE TABLE routines (id TEXT)")
    with pytest.raises(sqlite3.OperationalError):                    # anything but a missing table is not "none"
        earliest_scheduled_run_at(conn)


@pytest.mark.asyncio
async def test_next_routine_due_at_reads_through_the_handlers_connection_and_raises_when_it_cannot(monkeypatch):
    import topos.core.handlers as hub

    conn = sqlite3.connect(":memory:", check_same_thread=False)
    _routines(conn, [("one", "e1", 1, "scheduled", "2026-12-02T07:00:00Z", None)])
    monkeypatch.setattr(hub, "get_db_connection", lambda: conn)
    assert await idle_sleep.next_routine_due_at() == "2026-12-02T07:00:00+00:00"
    monkeypatch.setattr(hub, "get_db_connection", lambda: None)
    with pytest.raises(RuntimeError):
        await idle_sleep.next_routine_due_at()


# -- the app's wiring -----------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_app_wires_the_exit_and_the_local_request_wake(monkeypatch, tmp_path):
    from topos import app as app_module
    from topos import node_stop
    from topos.config.settings import settings
    from topos.testing.lifespan import LifespanManager

    made: list = []
    asked: list[str] = []

    class Client:
        def __init__(self, control_plane_url, api_key, handler, verify_ssl=True):
            made.append(self)

        def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        async def send_message(self, message) -> None:
            pass

        def set_device_info_snapshot(self, payload) -> None:
            pass

    monkeypatch.setattr(settings, "control_plane_url", "ws://example.test/ws/engine", raising=False)
    monkeypatch.setattr(settings, "topos_database_path", str(tmp_path / "engine.db"))
    monkeypatch.setattr(app_module, "ControlPlaneClient", Client, raising=True)
    monkeypatch.setattr(node_stop, "request_exit", lambda reason: asked.append(reason) or True)
    assert any(middleware.cls is idle_sleep.LocalRequestWakes for middleware in app_module.app.user_middleware)
    async with LifespanManager(app_module.app):
        assert len(made) == 1
        made[0].on_idle_exit()
    assert asked == ["idle_sleep"]


def test_a_decisions_why_reaches_the_log_only_as_a_code_word():
    """NR181: a frame's text is never logged. The control plane sends codes; anything else is written as "other"."""
    assert idle_sleep.reason_code("owner_active") == "owner_active"
    assert idle_sleep.reason_code("routine_due_600") == "routine_due_600"
    for text in ("", None, 7, "Owner Active", "the owner opened the app at 14:02", "a" * 41, "naïve", "a-b"):
        assert idle_sleep.reason_code(text) == "other", text


@pytest.mark.asyncio
async def test_a_stop_ends_a_node_that_is_asleep(monkeypatch):
    """A node asleep after a ``disconnect`` is still a running process: its stop finds nothing to say goodbye on,
    ends the wait at once, and leaves no client thread."""
    import time

    exits: list[str] = []
    client, state, connect, ws = await _sleep_end_to_end(monkeypatch, action="disconnect", exits=exits)
    thread = client._thread
    try:
        await _until(lambda: client.get_connection_status()["state"] == "asleep")
        began = time.monotonic()
        await client.stop()
        assert time.monotonic() - began < 3
        assert not thread.is_alive()
    finally:
        _reap_client_thread(client, thread)
    assert len(connect.sockets) == 1 and len(_frames(ws, "engine_goodbye")) == 1 and not exits
    assert client.get_connection_status()["state"] == "idle"


@pytest.mark.asyncio
async def test_a_request_is_settled_after_fifteen_seconds_even_with_work_in_hand(monkeypatch):
    """Work that arrives right after the node asked must not leave the request open: a ``sleep`` that came minutes
    later, the moment the work ended, would be for a moment long gone."""
    client, state, clock, ws = _unit(monkeypatch)
    request = await _idle_then_ask(client, clock, ws)
    state.work = idle_sleep.LocalWork(owner_idle_seconds=10**6, jobs_running=1)
    clock.advance(idle_sleep.DECISION_SECONDS + 1)
    await client._idle_check()
    assert client._idle_timer.request_id is None
    state.work = NOTHING_IN_HAND
    await client._schedule_inbound_message(ws, _decision(request["id"], "sleep"))
    assert client._sleep_task is None and not ws.closed and not _frames(ws, "engine_goodbye")
