"""The goodbye and the idle-sleep handshake over a real websocket (PRD_TOPOS_ASLEEP_STATE §4.2, §4.3).

The other suites drive the client against scripted sockets, which say nothing of what the websocket library puts on
the wire. Here a stand-in control plane listens on a loopback port inside the test and the real client thread
connects to it, so what is checked is what a control plane would see: the frames in order, then a close with code
1000, and after an accepted sleep no second connection.

No node is started and no database is opened: the client is handed its readers, and its handler answers nothing.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from websockets.asyncio.server import serve

from topos import idle_sleep
from topos.control_plane_client import ControlPlaneClient
from tests.topos.test_control_plane_client import _reap_client_thread, _until


class _ControlPlane:
    """Accepts the node's socket, keeps what each connection sent and how it closed, and answers a sleep request
    with ``decision`` when one is set."""

    def __init__(self, decision: str | None = None):
        self.decision = decision
        self.connections: list[dict] = []

    async def handle(self, ws) -> None:
        seen = {"frames": [], "close_code": None, "authorization": ws.request.headers.get("Authorization")}
        self.connections.append(seen)
        try:
            async for raw in ws:
                frame = json.loads(raw)
                seen["frames"].append(frame)
                if frame.get("type") == "engine_sleep_request" and self.decision:
                    await ws.send(json.dumps({"id": frame["id"], "type": "engine_sleep_decision", "payload": {
                        "decision": self.decision, "retry_after_seconds": 60, "why": "nothing_due"}}))
        finally:
            seen["close_code"] = ws.close_code

    def types(self, index: int = 0) -> list[str]:
        return [frame.get("type") for frame in self.connections[index]["frames"]]


async def _connected(monkeypatch, control_plane: _ControlPlane, *, idle: float = 0, action: str = "exit"):
    monkeypatch.setattr(idle_sleep, "seconds", lambda: idle)
    monkeypatch.setattr(idle_sleep, "action", lambda: action)
    server = await serve(control_plane.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    async def handler(_message):
        return None

    async def no_routine():
        return None

    client = ControlPlaneClient(control_plane_url=f"ws://127.0.0.1:{port}/ws/engine", api_key="test-key",
                                handler=handler, verify_ssl=True)
    client.local_work = lambda: idle_sleep.LocalWork(owner_idle_seconds=10**6)
    client.next_routine_due_at = no_routine
    client._idle_check_seconds = 0.05
    return server, client


@pytest.mark.asyncio
async def test_a_stop_reaches_the_control_plane_as_a_goodbye_then_a_clean_close(monkeypatch):
    control_plane = _ControlPlane()
    server, client = await _connected(monkeypatch, control_plane)
    client.start()
    thread = client._thread
    try:
        assert await client.wait_until_connected(timeout_s=10.0)
        await client.send_message({"id": "r", "type": "engine_register", "payload": {"status": "connected"}})
        await client.stop()
        await _until(lambda: control_plane.connections and control_plane.connections[0]["close_code"] is not None)
    finally:
        _reap_client_thread(client, thread)
        server.close()
        await server.wait_closed()
    seen = control_plane.connections[0]
    assert seen["authorization"] == "Bearer test-key"
    assert control_plane.types() == ["engine_register", "engine_goodbye"]
    goodbye = seen["frames"][-1]
    assert set(goodbye) == {"id", "type", "payload"} and set(goodbye["payload"]) == {"reason", "occurred_at"}
    assert goodbye["payload"]["reason"] == "stopping"
    assert seen["close_code"] == 1000
    assert len(control_plane.connections) == 1


@pytest.mark.parametrize("action", ["exit", "disconnect"])
@pytest.mark.asyncio
async def test_an_accepted_sleep_reaches_the_control_plane_as_request_goodbye_close(monkeypatch, action):
    control_plane = _ControlPlane(decision="sleep")
    server, client = await _connected(monkeypatch, control_plane, idle=0.3, action=action)
    exits: list[str] = []
    client.on_idle_exit = lambda: exits.append("exit")
    client.start()
    thread = client._thread
    try:
        await _until(lambda: control_plane.connections and control_plane.connections[0]["close_code"] is not None,
                     timeout=15)
        control_plane.decision = None   # a node woken below asks again, 0.3 s idle later: it gets no answer
        seen = control_plane.connections[0]
        assert control_plane.types() == ["engine_sleep_request", "engine_goodbye"]
        request, goodbye = seen["frames"]
        assert set(request["payload"]) == {"idle_seconds", "jobs_running", "inflight", "next_routine_due_at"}
        assert request["payload"]["next_routine_due_at"] is None and "status" not in request
        assert goodbye["payload"]["reason"] == "idle" and "expect_back_by" not in goodbye["payload"]
        assert seen["close_code"] == 1000
        await asyncio.sleep(1.5)
        assert len(control_plane.connections) == 1, "it came back without being woken"
        if action == "exit":
            await _until(lambda: exits == ["exit"])
            assert not thread.is_alive()
        else:
            assert not exits and thread.is_alive() and client.asleep
            assert client.note_local_activity("a local request") is True
            await _until(lambda: len(control_plane.connections) == 2, timeout=10)
    finally:
        await client.stop()
        _reap_client_thread(client, thread)
        server.close()
        await server.wait_closed()
    if action == "disconnect":
        # The stop of the woken node is its own goodbye, on its own connection.
        await _until(lambda: control_plane.connections[1]["close_code"] is not None)
        assert control_plane.types(1)[-1] == "engine_goodbye"
        assert control_plane.connections[1]["frames"][-1]["payload"]["reason"] == "stopping"


@pytest.mark.asyncio
async def test_a_stay_keeps_the_socket_open(monkeypatch):
    control_plane = _ControlPlane(decision="stay")
    server, client = await _connected(monkeypatch, control_plane, idle=0.3)
    client.start()
    thread = client._thread
    try:
        await _until(lambda: control_plane.connections and "engine_sleep_request" in control_plane.types(),
                     timeout=15)
        await asyncio.sleep(1.0)
        # Still connected, and it has not asked again: a stay is waited out for 60 s here (30 s at the least).
        assert control_plane.connections[0]["close_code"] is None and client.get_connection_status()["connected"]
        assert control_plane.types() == ["engine_sleep_request"]
    finally:
        await client.stop()
        _reap_client_thread(client, thread)
        server.close()
        await server.wait_closed()
