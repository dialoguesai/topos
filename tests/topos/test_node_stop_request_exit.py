"""An accepted idle sleep with the ``exit`` action ends the process cleanly, with code 0 (PRD_TOPOS_ASLEEP_STATE §4.3).

A hosted node that sleeps stops its container by exiting. The node cannot signal itself to get there: uvicorn raises
a signal it handled again once it has shut down, so a node stopped by SIGTERM ends killed by SIGTERM (the second test
below shows it, as ``test_node_stop_bl168`` does for ``uvicorn.run``). So the serving entry point hands
``node_stop`` its server (``node_stop.serve``), and ``node_stop.request_exit`` begins the node's own stop and then
asks that server to exit.
"""
from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from topos import node_stop
from topos.runtime_shutdown import begin_runtime, current_generation


@pytest.fixture(autouse=True)
def _fresh_run(monkeypatch):
    """Each test in its own runtime generation, with no forced exit armed and no server left registered."""
    monkeypatch.setenv("TOPOS_SHUTDOWN_EXIT_DEADLINE_SECONDS", "0")
    monkeypatch.setattr(node_stop, "_stop_begun", threading.Event())
    monkeypatch.setattr(node_stop, "_exit_request", None)
    begin_runtime("test")
    node_stop.bind_loop(None)
    yield
    # A stop these tests began must not be the state the next test starts in.
    begin_runtime("test-done")
    node_stop.bind_loop(None)


def test_request_exit_begins_the_nodes_stop_and_then_asks_the_server():
    order: list[str] = []
    node_stop.set_exit_request(lambda: order.append(
        "asked" if current_generation().is_stop_requested() else "asked before the stop began"))
    assert node_stop.request_exit("idle_sleep") is True
    assert order == ["asked"]
    assert current_generation().reason == "idle_sleep"
    assert node_stop._stop_begun.is_set(), "the forced-exit timer was not started for this stop"
    assert node_stop.begin_stop("signal") is False, "the stop a signal begins was not the one already begun"


def test_request_exit_with_no_server_registered_stops_the_node_and_says_so(caplog):
    assert node_stop.request_exit("idle_sleep") is False
    assert current_generation().is_stop_requested()
    assert any("no server said how" in record.getMessage() for record in caplog.records)


def test_a_server_that_cannot_be_asked_never_raises(caplog):
    def broken():
        raise RuntimeError("the tray is gone")

    node_stop.set_exit_request(broken)
    assert node_stop.request_exit("idle_sleep") is False
    assert any("could not be asked to exit" in record.getMessage() for record in caplog.records)


def test_the_foreground_entry_point_serves_through_node_stop():
    """``topos-node`` without a tray: the one call that registers its server for ``request_exit``."""
    import inspect

    from topos.cli import commands, tray

    assert "node_stop.serve(app" in inspect.getsource(commands._run_node)
    assert "node_stop.set_exit_request(" in inspect.getsource(tray.serve_with_tray)


_SERVER = textwrap.dedent(
    """
    import sys, threading
    from topos import node_stop

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                    print("started", flush=True)
                    if sys.argv[2] == "idle":
                        # What an accepted idle sleep does, from a thread that is not the server's.
                        threading.Timer(0.5, lambda: node_stop.request_exit("idle_sleep")).start()
                elif message["type"] == "lifespan.shutdown":
                    print("shutdown-ran", flush=True)
                    await send({"type": "lifespan.shutdown.complete"})
                    return

    node_stop.enable_exit_deadline()
    node_stop.serve(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning", **node_stop.uvicorn_options())
    print("serve-returned", flush=True)
    """
)


def _run_server(tmp_path, how: str):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    script = tmp_path / "server.py"
    script.write_text(_SERVER)
    tree = os.path.dirname(os.path.dirname(os.path.abspath(node_stop.__file__)))   # the topos under test
    env = dict(os.environ, HOME=str(tmp_path), TOPOS_SHUTDOWN_DRAIN_SECONDS="1",
               TOPOS_SHUTDOWN_EXIT_DEADLINE_SECONDS="20", PYTHONUNBUFFERED="1",
               PYTHONPATH=os.pathsep.join([tree, os.environ.get("PYTHONPATH", "")]))
    return subprocess.Popen([sys.executable, str(script), str(port), how], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


@pytest.mark.skipif(os.name != "posix", reason="POSIX exit statuses")
def test_an_idle_exit_ends_the_process_with_code_zero(tmp_path):
    proc = _run_server(tmp_path, "idle")
    try:
        output, _ = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 0, (proc.returncode, output[-800:])
    # The app's own shutdown ran, and the entry point got its call back: a clean stop, not the forced exit.
    assert "shutdown-ran" in output and "serve-returned" in output, output[-800:]
    assert "exiting now" not in output


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals")
def test_a_signal_still_ends_the_process_as_it_did_under_uvicorn_run(tmp_path):
    """The same server stopped by SIGTERM: a clean shutdown, then killed by the signal uvicorn raises again. This
    is today's behaviour for every signalled node, kept; and it is why an idle exit does not signal itself."""
    proc = _run_server(tmp_path, "signal")
    try:
        deadline = time.monotonic() + 30
        line = ""
        while time.monotonic() < deadline and "started" not in line:
            line = proc.stdout.readline()
        assert "started" in line
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)
        output = proc.stdout.read()
    finally:
        if proc.poll() is None:
            proc.kill()
    assert "shutdown-ran" in output, output[-800:]
    assert proc.returncode == -signal.SIGTERM, (proc.returncode, output[-800:])
    assert "serve-returned" not in output


def test_under_the_tray_an_idle_exit_closes_the_tray_and_stops_the_server(monkeypatch):
    """With the tray, the main thread sits in the tray's loop: asking the server alone would leave a process with
    a tray and no node. The exit closes the tray, and the tray's end stops the server as a Quit does."""
    import uvicorn

    from topos.cli import tray
    from topos.features.entities import rebuild_subprocess

    order: list[str] = []

    class FakeServer:
        def __init__(self, config):
            self.should_exit = False

        def run(self):
            while not self.should_exit:
                time.sleep(0.01)
            order.append("server-exit")

    class FakeTray:
        pending_profile_action = None

        def __init__(self, **kwargs):
            self._on_quit = kwargs["on_quit"]
            self._closed = threading.Event()

        def _close_tray_only(self):
            order.append("tray-closed")
            self._closed.set()

        def run(self):
            # The node asks for its own exit from a thread that is not this one (the control-plane client's).
            threading.Timer(0.05, lambda: order.append(f"asked={node_stop.request_exit('idle_sleep')}")).start()
            assert self._closed.wait(5), "the tray was never closed"
            self._on_quit()   # what ToposTray.run's finally does

    monkeypatch.setattr(uvicorn, "Config", lambda *a, **k: None)
    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    monkeypatch.setattr(tray, "ToposTray", FakeTray)
    monkeypatch.setattr(rebuild_subprocess, "signal_rebuild_children", lambda *a, **k: 0)
    tray.serve_with_tray(object(), host="127.0.0.1", port=0, log_config=None, version="t", package_name="p")
    assert "tray-closed" in order and "server-exit" in order, order
    deadline = time.monotonic() + 2
    while "asked=True" not in order and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "asked=True" in order, order
