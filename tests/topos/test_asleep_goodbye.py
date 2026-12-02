"""Asleep state, the node's side of slice 1b (PRD_TOPOS_ASLEEP_STATE §4.2): a node that leaves on purpose says so.

Before this a graceful stop, a crash and a dropped network all reached the control plane as the same closed socket.
Now the client sends ``engine_goodbye`` after its drain and before its close, the register and heartbeat say when the
process started, and a client that finds the machine was suspended reconnects at once and says how long.

The frames are checked key for key: the control plane's side is written against exactly these shapes.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from datetime import datetime

import pytest

import topos.control_plane_client as control_plane_client
from topos.control_plane_client import ControlPlaneClient
from tests.topos.test_control_plane_client import (FakeConnect, FakeWebSocket, ScriptedWebSocket, StayOpenWebSocket,
                                                   _reap_client_thread, _until)


def _client(handler=None) -> ControlPlaneClient:
    async def nothing(_message):
        return None

    return ControlPlaneClient(control_plane_url="wss://cp.example/ws/engine", api_key="test-key",
                              handler=handler or nothing, verify_ssl=True)


def _frames(ws, kind: str) -> list[dict]:
    return [frame for frame in map(json.loads, ws.sent) if frame.get("type") == kind]


def _assert_goodbye(frame: dict, reason: str, *, expect_back_by: str | None = None) -> None:
    """The exact shape: an id, the type, a payload of reason and time (and the hint when there is one). No status:
    a control plane from before the goodbye drops an unknown frame silently only when it has no terminal status."""
    assert set(frame) == {"id", "type", "payload"}, frame
    assert str(uuid.UUID(frame["id"])) == frame["id"]
    assert frame["type"] == "engine_goodbye"
    payload = frame["payload"]
    assert set(payload) == {"reason", "occurred_at"} | ({"expect_back_by"} if expect_back_by else set()), payload
    assert payload["reason"] == reason
    assert datetime.fromisoformat(payload["occurred_at"]).utcoffset().total_seconds() == 0
    if expect_back_by:
        assert payload["expect_back_by"] == expect_back_by


# -- the goodbye on both stop paths ---------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_stop_says_goodbye_after_the_drain_and_before_the_close(monkeypatch):
    """The client-thread path (production). The ask in hand still replies first; the goodbye is the last frame on
    the socket, and it is there when the socket closes."""
    ws = ScriptedWebSocket()
    monkeypatch.setattr(control_plane_client, "connect", FakeConnect(ws))
    started = threading.Event()

    async def handler(message):
        started.set()
        await asyncio.sleep(0.3)
        return {"id": message["id"], "status": "ok", "payload": {}}

    client = _client(handler)
    client.start()
    thread = client._thread
    try:
        assert await client.wait_until_connected(timeout_s=5.0)
        ws.inbox.put(json.dumps({"id": "in-hand", "type": "alpha", "payload": {}}))
        await _until(started.is_set)
        await client.stop()
    finally:
        _reap_client_thread(client, thread)
    before_close = [json.loads(frame) for frame in ws.sent_before_close]
    assert [frame.get("type") or frame.get("id") for frame in before_close] == ["alpha", "engine_goodbye"], before_close
    _assert_goodbye(before_close[-1], "stopping")
    assert ws.closed and len(_frames(ws, "engine_goodbye")) == 1


@pytest.mark.asyncio
async def test_a_stop_on_the_callers_own_loop_says_goodbye_too(monkeypatch):
    """The legacy path: no client thread, ``_run`` a task on the caller's loop."""
    ws = StayOpenWebSocket([])
    monkeypatch.setattr(control_plane_client, "connect", FakeConnect(ws))
    client = _client()
    client._task = asyncio.create_task(client._run())
    await _until(lambda: client._ws is ws)
    await client.stop()
    assert ws.closed
    goodbyes = _frames(ws, "engine_goodbye")
    assert len(goodbyes) == 1 and json.loads(ws.sent[-1]) == goodbyes[0]
    _assert_goodbye(goodbyes[0], "stopping")
    assert client.get_connection_status()["state"] == "idle"


@pytest.mark.asyncio
async def test_a_stop_with_no_connection_sends_nothing():
    client = _client()
    await client.stop()
    assert await client._send_goodbye("stopping") is False


class _RefusesGoodbye(StayOpenWebSocket):
    """A socket whose send fails, or never returns, for the goodbye only."""

    def __init__(self, how: str):
        super().__init__([])
        self.how = how

    async def send(self, message):
        if "engine_goodbye" in message:
            if self.how == "raises":
                raise OSError("socket is gone")
            await asyncio.sleep(3600)
        await super().send(message)


@pytest.mark.parametrize("path", ["thread", "same_loop"])
@pytest.mark.parametrize("how", ["raises", "hangs"])
@pytest.mark.asyncio
async def test_a_goodbye_that_cannot_be_sent_never_fails_or_holds_the_stop(monkeypatch, path, how):
    monkeypatch.setattr(control_plane_client, "GOODBYE_SEND_SECONDS", 0.2)
    ws = _RefusesGoodbye(how)
    monkeypatch.setattr(control_plane_client, "connect", FakeConnect(ws))
    client = _client()
    thread = None
    if path == "thread":
        client.start()
        thread = client._thread
        assert await client.wait_until_connected(timeout_s=5.0)
    else:
        client._task = asyncio.create_task(client._run())
        await _until(lambda: client._ws is ws)
    began = time.monotonic()
    try:
        await client.stop()
    finally:
        _reap_client_thread(client, thread)
    assert time.monotonic() - began < 3, "the goodbye held the stop"
    assert ws.closed and not _frames(ws, "engine_goodbye")
    assert client.get_connection_status()["state"] == "idle"


@pytest.mark.asyncio
async def test_one_goodbye_per_connection():
    """A stop that follows an idle sleep or a sleep notice finds the goodbye said: it is not said twice."""
    client = _client()
    client._ws = ws = FakeWebSocket([])
    assert await client._send_goodbye("idle", expect_back_by="2026-12-02T07:00:00+00:00") is True
    assert await client._send_goodbye("stopping") is False
    goodbyes = _frames(ws, "engine_goodbye")
    assert len(goodbyes) == 1
    _assert_goodbye(goodbyes[0], "idle", expect_back_by="2026-12-02T07:00:00+00:00")


# -- what the register says -----------------------------------------------------------------------------------------

def test_register_and_heartbeat_say_when_the_process_started_and_that_it_says_goodbye():
    from topos import process_start
    from topos.engine import registration

    first, second = registration.build_engine_register_message(), registration.build_engine_register_message()
    beat = registration.build_engine_heartbeat_message()
    started = first["payload"]["process_started_at"]
    assert started == process_start.ISO
    assert datetime.fromisoformat(started).utcoffset().total_seconds() == 0
    # The same value on every message of one process: a reconnect is told from a restart by it.
    assert second["payload"]["process_started_at"] == started == beat["payload"]["process_started_at"]
    assert first["id"] != second["id"]
    for message in (first, second, beat):
        assert message["payload"]["capabilities"]["presence_goodbye_v1"] == 1
        # Only a client that found the machine was suspended adds this, to one message (below).
        assert "wall_clock_jump_seconds" not in message["payload"]
    assert registration.build_engine_capabilities()["presence_goodbye_v1"] == 1


@pytest.mark.asyncio
async def test_the_first_register_sent_is_timed_from_the_process_start(caplog):
    client = _client()
    client._ws = ws = FakeWebSocket([])
    with caplog.at_level(logging.INFO, logger="topos.control_plane_client"):
        await client.send_message({"id": "r1", "type": "engine_register", "payload": {}})
        await client.send_message({"id": "r2", "type": "engine_register", "payload": {}})
    lines = [record.getMessage() for record in caplog.records if "engine_register sent" in record.getMessage()]
    assert len(lines) == 1 and "after the process started" in lines[0], lines
    assert [json.loads(frame)["id"] for frame in ws.sent] == ["r1", "r2"]


# -- the machine was suspended --------------------------------------------------------------------------------------

class _Clocks:
    """A wall clock that can be moved ahead of the monotonic one, as a suspend moves it."""

    def __init__(self, client: ControlPlaneClient):
        self.ahead = 0.0
        client._wall_clock = lambda: time.time() + self.ahead


@pytest.mark.asyncio
async def test_a_backoff_ends_at_once_when_the_machine_wakes(caplog):
    client = _client()
    clocks = _Clocks(client)
    waiting = asyncio.create_task(client._wait_out_backoff(600.0))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    clocks.ahead = 3600.0   # an hour passed on the wall clock and none on the monotonic one
    began = time.monotonic()
    with caplog.at_level(logging.INFO, logger="topos.control_plane_client"):
        await asyncio.wait_for(waiting, timeout=control_plane_client.BACKOFF_SLICE_SECONDS + 2)
    assert time.monotonic() - began < control_plane_client.BACKOFF_SLICE_SECONDS + 1
    assert any("suspended" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_a_backoff_is_waited_out_without_a_jump_and_ends_at_a_stop_or_a_request():
    client = _client()
    clocks = _Clocks(client)
    clocks.ahead = control_plane_client.WALL_CLOCK_JUMP_SECONDS - 1   # set before the wait: no jump DURING it
    began = time.monotonic()
    await client._wait_out_backoff(0.3)
    assert 0.25 <= time.monotonic() - began < 2

    waiting = asyncio.create_task(client._wait_out_backoff(600.0))
    await asyncio.sleep(0.05)
    client._stop.set()
    await asyncio.wait_for(waiting, timeout=1)   # the stop ends it at once, not at the slice's end

    client = _client()
    waiting = asyncio.create_task(client._wait_out_backoff(600.0))
    await asyncio.sleep(0.05)
    client.reconnect_now("test")
    await asyncio.wait_for(waiting, timeout=control_plane_client.BACKOFF_SLICE_SECONDS + 2)
    assert client._reconnect_asked is False


class _Reconnecting:
    """``connect`` that hands out a fresh socket each time and counts them."""

    def __init__(self):
        self.sockets: list[ScriptedWebSocket] = []

    def __call__(self, url, additional_headers=None, ssl=None, **kwargs):
        return self

    async def __aenter__(self):
        self.sockets.append(ScriptedWebSocket())
        return self.sockets[-1]

    async def __aexit__(self, exc_type, exc, tb):
        return False


@pytest.mark.asyncio
async def test_the_first_presence_message_after_a_suspend_says_how_long(monkeypatch):
    """The wall clock ran an hour ahead between two connections: the first register or heartbeat on the new one
    carries ``wall_clock_jump_seconds``, once. The frame is the heartbeat here, because a process sends
    ``engine_register`` once in its life (the control plane reads a second one as a restart)."""
    connect = _Reconnecting()
    monkeypatch.setattr(control_plane_client, "connect", connect)
    client = _client()
    client._backoff = control_plane_client.ExponentialBackoff(
        control_plane_client.ResilienceConfig(initial_backoff_s=0.05, max_backoff_s=0.05, jitter_ratio=0.0))
    clocks = _Clocks(client)
    client.start()
    thread = client._thread
    try:
        await _until(lambda: len(connect.sockets) == 1 and client._ws is connect.sockets[0])
        await client.send_message({"id": "r", "type": "engine_register", "payload": {"status": "connected"}})
        clocks.ahead = 3600.0
        connect.sockets[0].closed_event.set()   # the socket the machine slept on is dead
        await _until(lambda: len(connect.sockets) == 2 and client._ws is connect.sockets[1])
        await client.send_message({"id": "h1", "type": "engine_heartbeat", "payload": {"status": "connected"}})
        await client.send_message({"id": "h2", "type": "engine_heartbeat", "payload": {"status": "connected"}})
    finally:
        await client.stop()
        _reap_client_thread(client, thread)
    register = json.loads(connect.sockets[0].sent[0])
    assert register["id"] == "r" and "wall_clock_jump_seconds" not in register["payload"]
    first, second = [json.loads(frame) for frame in connect.sockets[1].sent[:2]]
    jump = first["payload"]["wall_clock_jump_seconds"]
    assert first["id"] == "h1" and isinstance(jump, float) and 3599 <= jump <= 3601, first
    assert first["payload"]["status"] == "connected"
    assert second["id"] == "h2" and "wall_clock_jump_seconds" not in second["payload"]


@pytest.mark.asyncio
async def test_a_reconnect_with_no_suspend_says_nothing_of_one(monkeypatch):
    connect = _Reconnecting()
    monkeypatch.setattr(control_plane_client, "connect", connect)
    client = _client()
    client._backoff = control_plane_client.ExponentialBackoff(
        control_plane_client.ResilienceConfig(initial_backoff_s=0.05, max_backoff_s=0.05, jitter_ratio=0.0))
    clocks = _Clocks(client)
    client.start()
    thread = client._thread
    try:
        await _until(lambda: len(connect.sockets) == 1 and client._ws is connect.sockets[0])
        clocks.ahead = control_plane_client.WALL_CLOCK_JUMP_SECONDS - 5   # a clock correction, not a sleep
        connect.sockets[0].closed_event.set()
        await _until(lambda: len(connect.sockets) == 2 and client._ws is connect.sockets[1])
        await client.send_message({"id": "h1", "type": "engine_heartbeat", "payload": {}})
    finally:
        await client.stop()
        _reap_client_thread(client, thread)
    assert "wall_clock_jump_seconds" not in json.loads(connect.sockets[1].sent[0])["payload"]


# -- the operating system's sleep notice (§4.6) ---------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_sleep_notice_says_goodbye_and_holds_the_socket_closed_until_the_wake(monkeypatch):
    connect = _Reconnecting()
    monkeypatch.setattr(control_plane_client, "connect", connect)
    client = _client()
    client.start()
    thread = client._thread
    try:
        await _until(lambda: len(connect.sockets) == 1 and client._ws is connect.sockets[0])
        assert await client.note_system_sleep() is True
        first = connect.sockets[0]
        assert first.closed
        _assert_goodbye(json.loads(first.sent_before_close[-1]), "system_sleep")
        await _until(lambda: client.get_connection_status()["state"] == "asleep")
        await asyncio.sleep(control_plane_client.BACKOFF_SLICE_SECONDS + 0.3)
        assert len(connect.sockets) == 1, "it reconnected before the machine slept"
        assert await client.note_system_sleep() is False   # nothing open to say it on
        client.note_system_wake()
        await _until(lambda: len(connect.sockets) == 2 and client._ws is connect.sockets[1])
        assert client.asleep is False
    finally:
        await client.stop()
        _reap_client_thread(client, thread)
    # The stop's own goodbye goes on the new connection; the one the notice closed got exactly one.
    assert len(_frames(connect.sockets[0], "engine_goodbye")) == 1
    _assert_goodbye(_frames(connect.sockets[1], "engine_goodbye")[0], "stopping")


@pytest.mark.parametrize("how", ["the_clocks", "no_sleep_after_all"])
@pytest.mark.asyncio
async def test_a_sleep_notice_hold_ends_without_the_wake_notice(monkeypatch, how):
    """The shell may never send the wake notice. The clocks saying the machine slept end the hold; so does the
    bound, for a machine that did not sleep after all."""
    if how == "no_sleep_after_all":
        monkeypatch.setattr(control_plane_client, "SYSTEM_SLEEP_HOLD_SECONDS", 0.2)
    connect = _Reconnecting()
    monkeypatch.setattr(control_plane_client, "connect", connect)
    client = _client()
    clocks = _Clocks(client)
    client.start()
    thread = client._thread
    try:
        await _until(lambda: len(connect.sockets) == 1 and client._ws is connect.sockets[0])
        assert await client.note_system_sleep() is True
        await _until(lambda: client.get_connection_status()["state"] == "asleep")
        if how == "the_clocks":
            clocks.ahead = 1800.0
        await _until(lambda: len(connect.sockets) == 2, timeout=control_plane_client.BACKOFF_SLICE_SECONDS * 3 + 2)
    finally:
        await client.stop()
        _reap_client_thread(client, thread)


def _shell_app():
    from fastapi import FastAPI

    from topos.api import shell

    app = FastAPI()
    app.include_router(shell.router)
    return app


def test_the_sleep_notices_are_taken_from_the_local_shell_only(monkeypatch):
    from fastapi.testclient import TestClient

    from topos.core import state

    calls: list[str] = []

    class Client:
        async def note_system_sleep(self):
            calls.append("sleep")
            return True

        def note_system_wake(self):
            calls.append("wake")

    monkeypatch.setattr(state, "control_plane_client", Client(), raising=False)
    local = TestClient(_shell_app())   # its peer is "testclient", which the shell routes count as this machine
    assert local.post("/v1/shell/system-sleep").json() == {"goodbye_sent": True}
    assert local.post("/v1/shell/system-wake").json() == {"reconnecting": True}
    assert calls == ["sleep", "wake"]
    # A browser page reaches 127.0.0.1 too; its cross-site POST carries an Origin.
    for path in ("/v1/shell/system-sleep", "/v1/shell/system-wake"):
        assert local.post(path, headers={"Origin": "https://elsewhere.example"}).status_code == 403
    remote = TestClient(_shell_app(), client=("203.0.113.9", 4242))
    for path in ("/v1/shell/system-sleep", "/v1/shell/system-wake"):
        assert remote.post(path).status_code == 403
    assert calls == ["sleep", "wake"]


def test_the_sleep_notices_answer_on_a_node_with_no_control_plane_client(monkeypatch):
    from fastapi.testclient import TestClient

    from topos.core import state

    monkeypatch.setattr(state, "control_plane_client", None, raising=False)
    local = TestClient(_shell_app())
    assert local.post("/v1/shell/system-sleep").json() == {"goodbye_sent": False}
    assert local.post("/v1/shell/system-wake").json() == {"reconnecting": False}
