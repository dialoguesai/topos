"""Serve first: after a start, background work waits until the request that started the node has been answered.

A node that sleeps is started because someone asked it something. Until this module, a start also began, within its
first minute and each on its own fixed delay, the pipeline workers and their catch-up queueing, a graph reconcile,
the first full sweep of every share index, two table sweeps, the upgrade runner, the refresh loop and two
schedulers. Measured on a node with a 3.2 GiB database (30 Nov 2026): its event loop did not run for 2.75 s one
second after connecting, and failed to answer within 5 s twice in its first 20 s.

With ``TOPOS_START_GATE`` on, each of those starters asks this module before its first unit of work, in place of
its fixed delay, and is let go once the start has **settled**:

- ``engine_register`` has gone out (a node with no account counts as registered when its startup ends), and no
  request a person made has been in flight for ``TOPOS_START_QUIET_SECONDS`` (10). "A request a person made" is
  idle sleep's own test: a control-plane request outside the fast lane, which is mostly the control plane's timer
  reads; and a local HTTP request that is not a supervision read (``idle_sleep.LocalRequestWakes``);
- or ``TOPOS_START_SETTLE_MAX_SECONDS`` (120) have passed since the register (since the process started, on a
  node that never registered), so a busy owner cannot starve background work. After that the existing yield
  primitives apply as before (``owner_requests.pace``, ``answer_gate.hold_background_start``).

Once settled it stays settled for the life of the process: this is about a start, not about load.

**Order.** The starters are let go in ``ORDER``, ``STAGGER_SECONDS`` apart: builds of shares with no index first,
then owed index builds, pipeline recovery, the pipeline workers, the first sweep, then the rest. Staggered, not
serial: a build can take minutes, and holding stored writes' enrichment behind it would trade one wait for
another.

**Not gated.** Opening the database, connecting, registering, loading the sharing runtime, the start-up restore's
basis check of each share's index (it is what lets a shared question be answered), and storing a delivered write.

Off (the default), ``wait`` and ``after_start`` change nothing: every starter keeps its own fixed delay.

This module decides only when background work may begin. It is never read by anything that decides what a request
receives.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from typing import Callable, Optional

from . import process_start

logger = logging.getLogger("topos.start_gate")

ENV = "TOPOS_START_GATE"
QUIET_ENV = "TOPOS_START_QUIET_SECONDS"
MAX_ENV = "TOPOS_START_SETTLE_MAX_SECONDS"
DEFAULT_QUIET_SECONDS = 10.0
DEFAULT_MAX_SECONDS = 120.0
#: How often a waiting starter looks.
POLL_SECONDS = 0.25
#: The gap between one rank of starters and the next, once the start has settled.
STAGGER_SECONDS = 2.0
_ON = frozenset({"1", "true", "on", "yes"})

#: Every starter that waits here, in the order they are let go. A name not listed is refused (``wait`` raises), so
#: a new starter is added here, where its place in the order is decided, and the test that reads the call sites
#: (``tests/topos/test_start_gate.py``) holds each name to exactly one of them.
ORDER = (
    "missing_index_builds",     # the owner-change queue: shares with no index at all (index_rebuilds.py)
    "owed_index_builds",        # the refresh loop: restores, refreshes, catch-up, interests (refresh_loop.py)
    "pipeline_recovery",        # stale job recovery and the graph reconcile (app.py)
    "pipeline_workers",         # the three job lanes and their catch-up queueing (pipeline/job_runner.py)
    "index_sweep",              # the first full sweep of every share index (permissions_v2/runtime.py)
    "upgrades",                 # the upgrade runner's heavy steps (app.py)
    "nsfw_sweep",               # disclosure/nsfw_tags.py
    "disclosure_sweep",         # disclosure/disclosure_sweep.py
    "local_sync_scheduler",     # ingestion/local_sync_schedule.py
    "packs_auto_catchup",       # features/derivation/auto_catchup.py
    "scope_shadow",             # the scope head's warm, when armed (app.py)
    "sanitization_prewarm",     # the privacy filter's load, where it is still on (app.py)
)
_RANK = {name: rank for rank, name in enumerate(ORDER)}

_lock = threading.Lock()
_register_at: Optional[float] = None    # monotonic: the first engine_register went out (or startup ended, no account)
_last_request_at: Optional[float] = None
_in_flight = 0                          # requests a person made, in hand now
_settled_at: Optional[float] = None
_settled_why: Optional[str] = None
_began: dict[str, float] = {}           # starter -> seconds since the process started when it was let go


def enabled() -> bool:
    return os.environ.get(ENV, "").strip().lower() in _ON


def _seconds(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default
    return value if value >= 0 else default


def quiet_seconds() -> float:
    return _seconds(QUIET_ENV, DEFAULT_QUIET_SECONDS)


def settle_max_seconds() -> float:
    return _seconds(MAX_ENV, DEFAULT_MAX_SECONDS)


def pending() -> bool:
    """Whether a start is still being gated: on, and not settled yet. One attribute read once it has settled."""
    return _settled_at is None and enabled()


def note_register(*, clock: Callable[[], float] = time.monotonic) -> None:
    """The first ``engine_register`` went out, or startup ended on a node with no account. The first call counts."""
    global _register_at
    if _settled_at is not None:
        return
    with _lock:
        if _register_at is None:
            _register_at = clock()


def request_began(*, clock: Callable[[], float] = time.monotonic) -> None:
    """A request a person made arrived. Cheap; a no-op once the start has settled."""
    global _in_flight, _last_request_at
    if _settled_at is not None:
        return
    with _lock:
        _in_flight += 1
        _last_request_at = clock()


def request_ended(*, clock: Callable[[], float] = time.monotonic) -> None:
    global _in_flight, _last_request_at
    if _settled_at is not None:
        return
    with _lock:
        _in_flight = max(0, _in_flight - 1)
        _last_request_at = clock()


def settled(*, clock: Callable[[], float] = time.monotonic) -> bool:
    """Whether background work may begin. Always True with the gate off."""
    global _settled_at, _settled_why
    if _settled_at is not None or not enabled():
        return True
    now = clock()
    with _lock:
        if _settled_at is not None:
            return True
        base = _register_at if _register_at is not None else process_start.MONOTONIC
        why = None
        if now - base >= settle_max_seconds():
            why = "deadline"
        elif _register_at is not None and _in_flight == 0:
            quiet_since = max(_register_at, _last_request_at or _register_at)
            if now - quiet_since >= quiet_seconds():
                why = "quiet"
        if why is None:
            return False
        _settled_at, _settled_why = now, why
    logger.info("start settled (%s) %.1fs after the process started; background work may begin",
                why, max(0.0, now - process_start.MONOTONIC))
    try:
        from . import start_report

        start_report.note("settled_s", max(0.0, now - process_start.MONOTONIC))
        start_report.note("settled_by", why)
    except Exception:  # noqa: BLE001 -- a report must never cost the thing it reports on
        pass
    return True


def released(name: str, *, clock: Callable[[], float] = time.monotonic) -> bool:
    """Whether ``name`` may begin: the start has settled and its place in ``ORDER`` has come. True with the gate off."""
    rank = _RANK[name]
    if not enabled():
        return True
    if not settled(clock=clock):
        return False
    return clock() - (_settled_at or 0.0) >= rank * STAGGER_SECONDS


def _let_go(name: str, clock: Callable[[], float]) -> None:
    with _lock:
        _began.setdefault(name, max(0.0, clock() - process_start.MONOTONIC))


def wait(name: str, *, stop: Optional[Callable[[], bool]] = None, poll: float = POLL_SECONDS,
         clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> float:
    """Block the calling thread until ``name`` may begin, or ``stop()`` says the node is stopping. Returns the
    seconds waited: 0.0 at once with the gate off. Never call it on the event loop: use ``wait_async``."""
    if name not in _RANK:
        raise ValueError(f"unknown starter: {name}")
    if not enabled():
        return 0.0
    started = clock()
    while not released(name, clock=clock):
        if stop is not None and stop():
            return clock() - started
        sleep(poll)
    _let_go(name, clock)
    return clock() - started


async def wait_async(name: str, *, poll: float = POLL_SECONDS, clock: Callable[[], float] = time.monotonic,
                     sleep: Optional[Callable] = None) -> float:
    """``wait`` for a coroutine. Cancelling the task ends the wait."""
    if name not in _RANK:
        raise ValueError(f"unknown starter: {name}")
    if not enabled():
        return 0.0
    started = clock()
    while not released(name, clock=clock):
        await (sleep or asyncio.sleep)(poll)
    _let_go(name, clock)
    return clock() - started


async def after_start(name: str, fixed_delay: float, *, sleep: Optional[Callable] = None) -> None:
    """A starter's wait before its first unit of work: the gate when it is on, otherwise its own fixed delay,
    exactly as it was before this module (``sleep`` is the starter's own, so a test's stand-in still counts)."""
    if enabled():
        await wait_async(name)
    elif fixed_delay:
        await (sleep or asyncio.sleep)(fixed_delay)


def began() -> dict[str, float]:
    """Which starters have been let go, and how long after the process started. Empty with the gate off."""
    with _lock:
        return dict(_began)


def _report_settled() -> Optional[bool]:
    """For the start report: this module's answer with the gate on, None (the report's own rule) with it off."""
    return settled() if enabled() else None


def _reset_for_tests() -> None:
    global _register_at, _last_request_at, _in_flight, _settled_at, _settled_why
    with _lock:
        _register_at = _last_request_at = _settled_at = _settled_why = None
        _in_flight = 0
        _began.clear()
