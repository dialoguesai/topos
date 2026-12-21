"""The start gate (``topos/start_gate.py``): after a start, background work waits for the first request to be served.

Off by default, and off it changes nothing: every starter keeps its own fixed delay. On, a starter is let go once
the start has settled (the register is out and no request a person made has been in flight for the quiet time) or
the ceiling has passed, in the gate's order. Pinned here:

- the settle rule on a clock the test holds, including the three cases the design names: a request in flight
  (nothing begins), no request (everything has begun ten seconds after the register), requests every five seconds
  (everything has begun by the ceiling);
- the order and the stagger; that it stays settled; that a stopping node's waiters return;
- where it is fed (the control-plane client, the local-request middleware) and who waits on it: every name in
  ``ORDER`` is used by a starter in the package, and the starters that can be driven cheaply here are shown to do
  nothing while it is pending and to begin once it settles.
"""
from __future__ import annotations

import ast
import asyncio
import threading
import time
from pathlib import Path

import pytest

from topos import process_start, start_gate, start_report
from topos.control_plane_client import ControlPlaneClient

PACKAGE = Path(start_gate.__file__).resolve().parent
#: The clock's origin for every test here: the process's start, pinned (``_fresh``) to a number whose sums with
#: whole and half seconds are exact. These tests assert AT a boundary ("not at 12.9 s, at 13.0 s"), and the gate
#: computes "how long since" by subtracting two times on that origin. On the real origin, an arbitrary fraction,
#: (origin + 123.0) - (origin + 3.0) is 120 on one run and 119.99999999999999 on the next: they passed here and on
#: two CI runs, and four boundary assertions failed on a third, whose runner's process had started at 52.278615356.
ORIGIN = 1_000.0


class Clock:
    def __init__(self, at: float = 0.0):
        self.now = process_start.MONOTONIC + at

    def __call__(self) -> float:
        return self.now

    def at(self, seconds: float) -> "Clock":
        self.now = process_start.MONOTONIC + seconds
        return self


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    for name in (start_gate.ENV, start_gate.QUIET_ENV, start_gate.MAX_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(process_start, "MONOTONIC", ORIGIN)
    start_gate._reset_for_tests()
    start_report._reset_for_tests()
    yield
    start_gate._reset_for_tests()
    start_report._reset_for_tests()


@pytest.fixture
def gate_on(monkeypatch):
    """The gate on, with its ceiling out of reach: a node that never registers settles at the ceiling counted from
    the process's own start, and a test session is soon older than 120 s. The tests of the ceiling set it back."""
    monkeypatch.setenv(start_gate.ENV, "on")
    monkeypatch.setenv(start_gate.MAX_ENV, "1000000000")


def default_ceiling(monkeypatch) -> None:
    monkeypatch.delenv(start_gate.MAX_ENV, raising=False)


# -- off: nothing changes -----------------------------------------------------------------------------------------

def test_off_by_default_nothing_waits_and_a_starter_keeps_its_own_fixed_delay():
    assert start_gate.enabled() is False and start_gate.pending() is False
    assert start_gate.settled() is True
    assert all(start_gate.released(name) for name in start_gate.ORDER)
    assert start_gate.wait("index_sweep") == 0.0
    slept: list[float] = []

    async def sleep(seconds):
        slept.append(seconds)

    async def run():
        assert await start_gate.wait_async("nsfw_sweep") == 0.0
        await start_gate.after_start("nsfw_sweep", 15.0, sleep=sleep)
        await start_gate.after_start("nsfw_sweep", 0.0, sleep=sleep)

    asyncio.run(run())
    assert slept == [15.0]                       # its own delay, as before; no delay asked, none taken
    assert start_gate.began() == {}


def test_an_unknown_starter_is_refused_whether_the_gate_is_on_or_off(gate_on):
    with pytest.raises(ValueError):
        start_gate.wait("something_new")
    with pytest.raises(ValueError):
        asyncio.run(start_gate.wait_async("something_new"))


# -- the settle rule --------------------------------------------------------------------------------------------

def test_with_no_request_everything_has_begun_ten_seconds_after_the_register(gate_on):
    clock = Clock()
    assert start_gate.settled(clock=clock.at(2.0)) is False            # not registered yet
    start_gate.note_register(clock=clock.at(3.0))
    assert start_gate.settled(clock=clock.at(12.9)) is False
    assert start_gate.settled(clock=clock.at(13.0)) is True
    assert start_gate.pending() is False


def test_while_a_request_is_in_flight_nothing_begins_and_the_quiet_time_runs_from_its_end(gate_on):
    clock = Clock()
    start_gate.note_register(clock=clock.at(3.0))
    start_gate.request_began(clock=clock.at(4.0))
    assert start_gate.settled(clock=clock.at(60.0)) is False            # still in hand: nothing begins
    assert not any(start_gate.released(name, clock=clock) for name in start_gate.ORDER)
    start_gate.request_ended(clock=clock.at(61.0))
    assert start_gate.settled(clock=clock.at(70.9)) is False
    assert start_gate.settled(clock=clock.at(71.0)) is True


def test_with_requests_every_five_seconds_everything_has_begun_by_the_ceiling(gate_on, monkeypatch):
    default_ceiling(monkeypatch)
    clock = Clock()
    start_gate.note_register(clock=clock.at(3.0))
    at = 4.0
    while at < 122.9:
        start_gate.request_began(clock=clock.at(at))
        start_gate.request_ended(clock=clock.at(at + 0.2))
        assert start_gate.settled(clock=clock.at(min(at + 4.9, 122.9))) is False
        at += 5.0
    assert start_gate.settled(clock=clock.at(123.0)) is True            # the register + 120 s, whatever arrives


def test_a_node_that_never_registers_settles_at_the_ceiling_from_its_own_start(gate_on, monkeypatch):
    default_ceiling(monkeypatch)
    clock = Clock()
    assert start_gate.settled(clock=clock.at(119.9)) is False
    assert start_gate.settled(clock=clock.at(120.0)) is True


def test_the_two_times_are_settings(gate_on, monkeypatch):
    monkeypatch.setenv(start_gate.QUIET_ENV, "2")
    monkeypatch.setenv(start_gate.MAX_ENV, "30")
    clock = Clock()
    start_gate.note_register(clock=clock.at(1.0))
    start_gate.request_began(clock=clock.at(1.5))
    assert start_gate.settled(clock=clock.at(30.9)) is False
    assert start_gate.settled(clock=clock.at(31.0)) is True             # the ceiling, with a request still in hand
    monkeypatch.setenv(start_gate.QUIET_ENV, "not a number")
    assert start_gate.quiet_seconds() == start_gate.DEFAULT_QUIET_SECONDS


def test_once_settled_it_stays_settled(gate_on):
    clock = Clock()
    start_gate.note_register(clock=clock.at(1.0))
    assert start_gate.settled(clock=clock.at(11.0)) is True
    start_gate.request_began(clock=clock.at(12.0))                      # load after the start is not the gate's
    assert start_gate.settled(clock=clock.at(12.5)) is True
    assert start_gate._in_flight == 0


# -- order, and waiting -----------------------------------------------------------------------------------------

def test_starters_are_let_go_in_order_a_stagger_apart(gate_on):
    clock = Clock()
    start_gate.note_register(clock=clock.at(0.0))
    assert start_gate.settled(clock=clock.at(10.0)) is True
    for rank, name in enumerate(start_gate.ORDER):
        due = 10.0 + rank * start_gate.STAGGER_SECONDS
        if rank:
            assert start_gate.released(name, clock=clock.at(due - 0.1)) is False, name
        assert start_gate.released(name, clock=clock.at(due)) is True, name
    assert start_gate.ORDER[:5] == ("missing_index_builds", "owed_index_builds", "pipeline_recovery",
                                    "pipeline_workers", "index_sweep")


def test_wait_blocks_until_released_and_records_when_it_began(gate_on):
    clock = Clock()
    start_gate.note_register(clock=clock.at(1.0))
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        clock.now += seconds

    clock.at(2.0)
    waited = start_gate.wait("pipeline_recovery", clock=clock, sleep=sleep)
    released_at = 11.0 + 2 * start_gate.STAGGER_SECONDS
    assert waited == pytest.approx(released_at - 2.0, abs=start_gate.POLL_SECONDS)
    assert start_gate.began()["pipeline_recovery"] == pytest.approx(released_at, abs=start_gate.POLL_SECONDS)
    assert slept and set(slept) == {start_gate.POLL_SECONDS}


def test_a_stopping_node_ends_the_wait_and_nothing_is_recorded(gate_on):
    stopping = threading.Event()
    done = []
    thread = threading.Thread(target=lambda: done.append(start_gate.wait("index_sweep", stop=stopping.is_set,
                                                                         poll=0.01)))
    thread.start()
    time.sleep(0.05)
    assert thread.is_alive()
    stopping.set()
    thread.join(2)
    assert not thread.is_alive() and done and "index_sweep" not in start_gate.began()


def test_the_start_report_takes_settled_from_the_gate_when_it_is_on(gate_on, monkeypatch):
    start_report.settled_by(start_gate._report_settled)
    start_report.mark("first_answer", clock=Clock(1.0))
    assert start_gate._report_settled() is False                        # on, and no register yet
    assert start_report.due(started=process_start.MONOTONIC, clock=Clock(60.0)) is None   # answered, not settled
    monkeypatch.setenv(start_gate.ENV, "off")
    assert start_gate._report_settled() is None                         # off: the report's own rule
    assert start_report.due(started=process_start.MONOTONIC, clock=Clock(60.0)) == "settled"


def test_settling_puts_when_and_why_in_the_start_report(gate_on):
    clock = Clock()
    start_gate.note_register(clock=clock.at(3.0))
    assert start_gate.settled(clock=clock.at(13.0))
    values = dict(part.split("=", 1) for part in start_report.line("settled").split(" ")[1:])
    assert values["settled_s"] == "13.000" and values["settled_by"] == "quiet"


# -- who feeds it -------------------------------------------------------------------------------------------------

def _client() -> ControlPlaneClient:
    async def nothing(_message):
        await asyncio.sleep(0.05)
        return {"ok": True}

    return ControlPlaneClient(control_plane_url="wss://cp.example/ws/engine", api_key="k", handler=nothing)


def test_the_client_counts_a_request_somebody_made_and_not_a_timer_read(gate_on, monkeypatch):
    client = _client()
    sent = []

    async def send(_ws, message):
        sent.append(message)
        return True

    monkeypatch.setattr(client, "_send_ws_json", send)

    async def run():
        await client._send_presence(object(), {"type": "engine_register", "payload": {}})
        assert start_gate._register_at is not None
        await client._schedule_inbound_message(object(), {"id": "h", "type": "healthcheck"})
        assert start_gate._in_flight == 0                               # the fast lane: mostly timer reads
        await client._schedule_inbound_message(object(), {"id": "q", "type": "query_scope", "payload": {}})
        assert start_gate._in_flight == 1
        await asyncio.gather(*list(client._inbound_tasks))
        await asyncio.sleep(0)
        assert start_gate._in_flight == 0 and start_gate._last_request_at is not None

    asyncio.run(run())


def test_a_local_request_counts_and_a_supervision_read_does_not(gate_on):
    from topos.idle_sleep import LocalRequestWakes

    seen = []

    async def app(scope, receive, send):
        seen.append((scope["path"], start_gate._in_flight))

    middleware = LocalRequestWakes(app)

    async def run():
        await middleware({"type": "http", "path": "/healthcheck"}, None, None)
        await middleware({"type": "http", "path": "/v1/shell/status"}, None, None)
        await middleware({"type": "http", "path": "/v1/query"}, None, None)

    asyncio.run(run())
    assert seen == [("/healthcheck", 0), ("/v1/shell/status", 0), ("/v1/query", 1)]
    assert start_gate._in_flight == 0


# -- who waits on it ----------------------------------------------------------------------------------------------

def _gate_calls() -> dict:
    """starter name -> the modules that pass it to the gate, read off the package's source."""
    found: dict = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        if path == Path(start_gate.__file__).resolve():
            continue
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"wait", "wait_async", "after_start", "released"}
                    and isinstance(node.func.value, ast.Name) and "start_gate" in node.func.value.id
                    and node.args and isinstance(node.args[0], ast.Constant)):
                continue
            found.setdefault(node.args[0].value, set()).add(str(path.relative_to(PACKAGE)))
    return found


def test_every_starter_in_the_order_waits_on_the_gate_and_nothing_else_does():
    calls = _gate_calls()
    assert set(calls) == set(start_gate.ORDER)
    assert calls["pipeline_workers"] == {"pipeline/job_runner.py"}
    assert calls["index_sweep"] == {"permissions_v2/runtime.py"}
    assert calls["missing_index_builds"] == {"permissions_v2/index_rebuilds.py"}
    assert calls["owed_index_builds"] == {"permissions_v2/refresh_loop.py"}
    assert calls["nsfw_sweep"] == {"disclosure/nsfw_tags.py"}
    assert calls["disclosure_sweep"] == {"disclosure/disclosure_sweep.py"}
    assert calls["local_sync_scheduler"] == {"ingestion/local_sync_schedule.py"}
    assert calls["packs_auto_catchup"] == {"features/derivation/auto_catchup.py"}
    for name in ("pipeline_recovery", "upgrades", "scope_shadow", "sanitization_prewarm"):
        assert calls[name] == {"app.py"}, name


def _settle_now(monkeypatch) -> None:
    monkeypatch.setenv(start_gate.QUIET_ENV, "0")
    monkeypatch.setattr(start_gate, "STAGGER_SECONDS", 0.0)
    start_gate.note_register()
    assert start_gate.settled()


def _until(condition, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def test_the_first_sweep_waits_for_the_gate(gate_on, monkeypatch):
    from topos.permissions_v2.runtime import Runtime

    swept = []

    class Index:
        def sweep(self):
            swept.append(time.monotonic())
            return 0

    runtime = object.__new__(Runtime)
    runtime._sweeper = None
    runtime._sweeper_stop = threading.Event()
    runtime._message_search_index = Index()
    runtime._refresh = None
    try:
        runtime._start_sweeper(interval=0.02)
        time.sleep(0.4)
        assert swept == []                                               # twenty intervals in: still waiting
        _settle_now(monkeypatch)
        assert _until(lambda: len(swept) >= 2)
        assert "index_sweep" in start_gate.began()
    finally:
        runtime._sweeper_stop.set()


def test_a_stopped_runtimes_sweeper_leaves_the_gate(gate_on):
    from topos.permissions_v2.runtime import Runtime

    runtime = object.__new__(Runtime)
    runtime._sweeper = None
    runtime._sweeper_stop = threading.Event()
    runtime._message_search_index = None
    runtime._refresh = None
    runtime._start_sweeper(interval=0.02)
    runtime._sweeper_stop.set()
    runtime._sweeper.join(3)
    assert not runtime._sweeper.is_alive()


def test_the_owner_change_queue_builds_nothing_until_the_gate_lets_it_go(gate_on, monkeypatch, tmp_path):
    from topos.permissions_v2.index_rebuilds import IndexRebuilds

    built = []
    rebuilds = IndexRebuilds(ledger=type("Ledger", (), {"identity": type("I", (), {"owner_id": "owner-1"})()})(),
                             root=tmp_path, index=lambda: None)
    monkeypatch.setattr(rebuilds, "_build", lambda grant_id: built.append(grant_id) or ("ready", 0, 0.0))
    try:
        assert rebuilds.request(["share-a", "share-b"]) == ["share-a", "share-b"]
        time.sleep(0.4)
        assert built == [] and rebuilds.owed() == {"share-a", "share-b"}  # asked for, owed, not begun
        _settle_now(monkeypatch)
        assert rebuilds.wait_idle(5) and built == ["share-a", "share-b"]
        assert "missing_index_builds" in start_gate.began()
    finally:
        rebuilds.close()


def test_the_pipeline_workers_queue_and_claim_nothing_until_the_gate_lets_them_go(gate_on, monkeypatch):
    from topos.pipeline import job_runner

    ran = []

    async def run_db(_conn_factory, function, *args):
        ran.append(function.__name__)
        raise asyncio.CancelledError          # the first thing the loop does after the gate: enough for this test

    monkeypatch.setattr(job_runner, "_run_db", run_db)
    monkeypatch.setattr(job_runner, "_enabled", lambda: True)

    async def run():
        task = asyncio.ensure_future(job_runner._worker_loop(lambda: None))
        await asyncio.sleep(0.4)
        assert ran == [] and not task.done()                             # waiting: no catch-up queued, no claim
        _settle_now(monkeypatch)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert ran == ["_enqueue_ai_tool_catchup"]

    asyncio.run(run())
    assert "pipeline_workers" in start_gate.began()


def test_a_sweep_that_starts_with_the_app_waits_for_the_gate_and_takes_no_fixed_delay(gate_on, monkeypatch):
    from topos.disclosure import nsfw_tags

    swept, slept = [], []

    def run_sweep(_connect, stop=None):
        swept.append(time.monotonic())

    async def sleep(seconds):
        slept.append(seconds)
        raise asyncio.CancelledError          # the wait between runs: the test ends here

    monkeypatch.setattr(nsfw_tags, "run_sweep", run_sweep)

    async def run():
        task = asyncio.ensure_future(nsfw_tags.run_at_startup(lambda: None, sleep=sleep))
        await asyncio.sleep(0.4)
        assert swept == [] and slept == []                               # no sweep, and not its 15 s either
        _settle_now(monkeypatch)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

    asyncio.run(run())
    assert len(swept) == 1 and slept == [nsfw_tags.RECHECK_SECONDS]


def test_with_the_gate_off_that_sweep_takes_its_own_fixed_delay_first(monkeypatch):
    from topos.disclosure import nsfw_tags

    order = []
    monkeypatch.setattr(nsfw_tags, "run_sweep", lambda _connect, stop=None: order.append("sweep"))

    async def sleep(seconds):
        order.append(seconds)
        if len(order) >= 3:
            raise asyncio.CancelledError

    async def run():
        with pytest.raises(asyncio.CancelledError):
            await nsfw_tags.run_at_startup(lambda: None, sleep=sleep)

    asyncio.run(run())
    assert order == [15.0, "sweep", nsfw_tags.RECHECK_SECONDS]
