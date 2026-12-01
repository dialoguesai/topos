"""Idle sleep: a node with nothing in hand asks the control plane whether it may sleep (PRD_TOPOS_ASLEEP_STATE §4.3).

Off unless ``TOPOS_IDLE_SLEEP_SECONDS`` is above 0. The control-plane client runs the handshake
(``control_plane_client.py``: ``engine_sleep_request``, ``engine_sleep_decision``, then ``engine_goodbye``); this
module holds what the handshake reads and its clock arithmetic, with no socket in it:

- the two settings (``seconds``, ``action``);
- what work this node has in hand, from memory (``local_work``);
- when its next scheduled routine is due (``next_routine_due_at``), one small read at request time;
- when to ask, and what a ``stay`` or a missing answer does to the next ask (``IdleTimer``);
- what wakes a node that went to sleep with the ``disconnect`` action (``LocalRequestWakes``, and the same
  ``local_work`` the client keeps reading while asleep).

**What counts as activity.** Work in hand at the moment of a check, never the time since the last request of any
type. The control plane sends every connected node small requests on a timer whether or not anyone is using it
(its routine scheduler's reads every 60 s, the open app's health probe, device and readiness reads), so a clock
that any request reset would never run out. Work in hand is:

- a request of the control plane's waiting for or holding a handler slot (the client counts these itself), and any
  such request from the moment it arrives, however quickly it is served: a search for someone the owner shares with
  is over between two checks, and a node in steady use by other people must not read as idle;
- one of the owner's own interactive requests in flight (``answer_gate.owner_frames``);
- a share's answer job queued or running (``answer_gate.active``);
- a pipeline job queued or running: imports, inbox deliveries, syncs, enrichment, catch-ups
  (``sharing_readiness.in_hand``, the counts each lane's claim and each running job already keep);
- the share-index catch-up pass after a restart, or a share index the node still owes (a grant that should have
  one, not proven served). A node that slept with an index unbuilt would, with the ``exit`` action, start every
  rebuild again at its next start and might never finish one. The price: an index whose build keeps failing keeps
  the node awake, and readiness's ``unserved_grants`` says which.

Any of these starts the idle clock again. Beside the clock, the owner must have made no interactive request for the
whole setting (``answer_gate.owner_idle_seconds``, which keeps its own time), and at the moment of asking nothing
at all may be in flight on the socket, a timer read included: that moment is simply not the one, and the next
check, seconds later, is.

Not read: ``answer_gate.is_background()``. It is a mark on the context of the work itself and is always false
anywhere else, so from here it would say nothing. Every pipeline job runs inside that mark and inside
``sharing_readiness.job_running``, and that count is what stands for it here.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Optional

from . import process_start, start_gate

EXIT, DISCONNECT = "exit", "disconnect"
ACTIONS = (EXIT, DISCONNECT)
#: An ``engine_sleep_request`` not answered within this long counts as ``stay``: a control plane from before the
#: handshake drops the frame without a word.
DECISION_SECONDS = 15.0
#: After a ``stay`` the node does not ask again sooner than this, whatever ``retry_after_seconds`` says or omits.
STAY_FLOOR_SECONDS = 30
#: Nor later than this, so one bad number cannot switch idle sleep off for good.
STAY_CEILING_SECONDS = 24 * 3600
#: The idle check runs this often, or for a short setting ten times inside it (``check_seconds``).
CHECK_SECONDS = 5.0
#: The routine read gives up after this long (the request then goes out without the time).
ROUTINE_READ_SECONDS = 5.0


def seconds() -> int:
    """``TOPOS_IDLE_SLEEP_SECONDS``: 0 (off) unless it is a number above 0."""
    from .config.settings import settings

    try:
        return max(0, int(getattr(settings, "topos_idle_sleep_seconds", 0) or 0))
    except (TypeError, ValueError):
        return 0


def action() -> str:
    """``TOPOS_IDLE_SLEEP_ACTION``: ``exit`` unless it says ``disconnect``."""
    from .config.settings import settings

    value = str(getattr(settings, "topos_idle_sleep_action", EXIT) or EXIT).strip().lower()
    return value if value in ACTIONS else EXIT


def check_seconds(idle_seconds: int) -> float:
    return min(CHECK_SECONDS, max(0.5, idle_seconds / 10.0))


@dataclass(frozen=True)
class LocalWork:
    """What this node has in hand now, apart from the control plane's requests (the client counts those)."""

    owner_frames: int = 0          # the owner's own interactive requests in flight
    owner_idle_seconds: int = 0    # whole seconds since the last one ended (since the process started, if none has)
    answers: bool = False          # a share's answer job is queued or running
    jobs_running: int = 0          # pipeline jobs running
    jobs_queued: int = 0           # pipeline jobs queued, as each lane's claim last counted them
    backlog_pass: bool = False     # the share-index catch-up pass after a restart is running
    indexes_owed: int = 0          # share indexes that should serve and are not proven to

    @property
    def in_hand(self) -> bool:
        return bool(self.owner_frames > 0 or self.answers or self.jobs_running > 0 or self.jobs_queued > 0
                    or self.backlog_pass or self.indexes_owed > 0)


def local_work() -> LocalWork:
    """Read from memory only: no query, and no lock but the two modules' own short ones."""
    from .permissions_v2 import answer_gate, sharing_readiness

    queued, running, backlog_pass, indexes_owed = sharing_readiness.in_hand()
    return LocalWork(
        owner_frames=answer_gate.owner_frames(),
        owner_idle_seconds=answer_gate.owner_idle_seconds(since=process_start.MONOTONIC, cap=10**9),
        answers=answer_gate.active(),
        jobs_running=sum(running.values()),
        jobs_queued=sum(queued.values()),
        backlog_pass=bool(backlog_pass),
        indexes_owed=int(indexes_owed),
    )


async def next_routine_due_at() -> Optional[str]:
    """The earliest time one of this node's enabled, scheduled routines is next due (ISO-8601 UTC), None when it
    has none. Raises when that cannot be read; the caller then says nothing about it, which the control plane
    reads as unknown and answers ``stay``.

    One indexed read of a table of a few rows, on a worker thread with that thread's own connection (resolved
    through ``topos.core.handlers``, as every handler's read is), closed again when the read is done."""
    def read() -> Optional[str]:
        import topos.core.handlers as hub

        from .core.state import close_thread_db_connection
        from .routines.store import earliest_scheduled_run_at

        try:
            conn = hub.get_db_connection()
            if conn is None:
                raise RuntimeError("database not available")
            return earliest_scheduled_run_at(conn)
        finally:
            close_thread_db_connection()

    return await asyncio.wait_for(asyncio.to_thread(read), timeout=ROUTINE_READ_SECONDS)


#: Paths a shell, a supervisor or the tray reads on a timer (the tray's own poll is ``/healthcheck`` and
#: ``/v1/shell/status`` every 5 s). They say nothing about anyone using the node, so they wake nothing.
SUPERVISION_PATHS = frozenset({"/", "/healthcheck", "/version"})
SUPERVISION_PREFIX = "/v1/shell/"


class LocalRequestWakes:
    """ASGI middleware: a local request ends a ``disconnect`` idle sleep, and the client connects again at once.

    The node is reached locally over HTTP, on its port or its owner socket (both serve this app), so "a local
    request" is any HTTP request that is not one of the supervision reads above. While the node is awake, which
    is always unless ``TOPOS_IDLE_SLEEP_ACTION=disconnect`` put it to sleep, this costs one attribute read.

    The same test feeds the start gate (``topos/start_gate.py``): while a start is still being gated, such a
    request counts as in hand until it is answered. Off, or once the start has settled, one more attribute read."""

    def __init__(self, app):
        from .core import state

        self.app = app
        self._state = state

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            client = self._state.control_plane_client
            asleep = getattr(client, "asleep", False) is True
            gated = start_gate.pending()
            if asleep or gated:
                path = str(scope.get("path") or "")
                if path not in SUPERVISION_PATHS and not path.startswith(SUPERVISION_PREFIX):
                    if asleep:
                        client.note_local_activity("a local request")
                    if gated:
                        # The start gate: a local request somebody made holds background work back while it is
                        # in hand, as a control-plane one does (topos/start_gate.py).
                        start_gate.request_began()
                        try:
                            await self.app(scope, receive, send)
                        finally:
                            start_gate.request_ended()
                        return
        await self.app(scope, receive, send)


def reason_code(value: object) -> str:
    """A decision's ``why`` as the log may carry it: the word itself when it is a short code (lower-case letters,
    digits, underscores), else ``other``. The control plane sends codes; anything else is not written down."""
    word = value if isinstance(value, str) else ""
    plain = 0 < len(word) <= 40 and word.isascii() and word.replace("_", "").isalnum() and word == word.lower()
    return word if plain else "other"


def retry_after(value: object) -> int:
    """A decision's ``retry_after_seconds`` as this node uses it: a whole number between the floor and the ceiling."""
    try:
        number = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        number = 0
    return max(STAY_FLOOR_SECONDS, min(STAY_CEILING_SECONDS, number))


class IdleTimer:
    """When to ask, on a monotonic clock the caller passes in.

    ``idle_since`` moves to now whenever work is seen in hand. The node asks once that is ``seconds`` old and
    ``ask_not_before`` has passed. A ``stay``, or no answer within ``DECISION_SECONDS``, starts the idle clock
    again, so the next ask is at least the whole setting away."""

    def __init__(self, idle_seconds: float, *, now: float):
        self.seconds = idle_seconds
        self.idle_since = now
        self.ask_not_before = now
        self.request_id: Optional[str] = None
        self.requested_at = 0.0
        #: What the request said of the next routine, kept for the goodbye's ``expect_back_by``.
        self.routine_due_at: Optional[str] = None

    def idle_for(self, now: float) -> float:
        return max(0.0, now - self.idle_since)

    def busy(self, now: float) -> None:
        self.idle_since = now

    def due(self, now: float) -> bool:
        return self.request_id is None and self.idle_for(now) >= self.seconds and now >= self.ask_not_before

    def asked(self, request_id: str, now: float, routine_due_at: Optional[str]) -> None:
        self.request_id, self.requested_at, self.routine_due_at = request_id, now, routine_due_at

    def unanswered(self, now: float) -> bool:
        return self.request_id is not None and now - self.requested_at >= DECISION_SECONDS

    def answers(self, request_id: object) -> bool:
        """True, once, for the id of the request that is waiting for its decision."""
        if self.request_id is None or request_id != self.request_id:
            return False
        self.request_id = None
        return True

    def stay(self, now: float, wait_seconds: float = 0.0) -> None:
        self.request_id = None
        self.idle_since = now
        self.ask_not_before = now + max(0.0, wait_seconds)
