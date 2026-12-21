"""What one start of the node cost, as one log line: seconds, megabytes and counts.

A node that is put to sleep and started on demand is judged by how soon after its process starts it answers. Until
this module the only number the node wrote about its own start was how long after ``process_start`` its first
``engine_register`` went out. The line here is written once per process, when the start has settled or
``REPORT_AFTER_SECONDS`` after the watcher began, whichever comes first:

``start_report reason=settled database_open_s=2.047 register_s=3.105 first_answer_s=3.110 ...``

**What is in it.** Seconds since ``process_start.MONOTONIC`` for the marks other modules set (``mark``), the
process's peak resident memory at the register mark and at the report, its resident memory now where the platform
says it cheaply (Linux), its CPU seconds, whether torch has been imported and how many models the model cache
holds, how many share indexes are proven, missing or not yet proven
(``sharing_readiness.index_counts``: memory and a stat per file, never a read), how many index builds ran, and what
other modules put in with ``note`` and ``count``. A value that was never set is ``-``.

**What is never in it.** An id, a path, a name or any text that came from data. Every value is a number or one of a
few fixed lower-case words; ``line`` drops anything else (``_safe``), so a caller cannot put more in by mistake.

Off with ``TOPOS_START_REPORT=off``: nothing is marked, counted or written.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import threading
import time
from typing import Callable, Optional

from . import process_start

logger = logging.getLogger("topos.start_report")

ENV = "TOPOS_START_REPORT"
_OFF = frozenset({"0", "false", "off", "no"})
#: The line is written this long after the watcher began, whatever has or has not happened by then.
REPORT_AFTER_SECONDS = 120.0
#: With no start gate, a start counts as settled this long after the first request somebody made was answered.
QUIET_SECONDS = 10.0
#: How often the watcher looks.
WATCH_SECONDS = 1.0
#: The marks, in the order the line gives them.
MARKS = ("database_open", "database_ready", "register", "first_answer")
#: What a value in the line may look like: a number, or one short lower-case word.
_VALUE = re.compile(r"-|-?[0-9]+(?:\.[0-9]+)?|[a-z][a-z0-9_]{0,23}")
_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")

_lock = threading.Lock()
_marks: dict[str, float] = {}       # mark -> seconds since the process started (the first call wins)
_notes: dict[str, object] = {}      # field -> a number or a fixed word, set by other modules
_counts: dict[str, int] = {}        # field -> how many times it happened
_written = False
#: Whether the start has settled, when another module knows better than this one (the start gate, once it is on).
_settled: Optional[Callable[[], Optional[bool]]] = None


def enabled() -> bool:
    return os.environ.get(ENV, "").strip().lower() not in _OFF


def _peak_rss_mb() -> Optional[float]:
    from .engine.memory_utils import get_process_rss_mb

    return get_process_rss_mb()


def _rss_mb() -> Optional[float]:
    """Resident memory now, where one small read gives it (Linux). None elsewhere: the peak still says."""
    try:
        with open("/proc/self/statm", "rb") as handle:
            pages = int(handle.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024)
    except Exception:  # noqa: BLE001 -- no /proc: not Linux
        return None


def _models_loaded() -> Optional[int]:
    """How many models the model cache holds now. Read without making the cache: a report must load nothing."""
    try:
        from .engine import model_cache

        cache = model_cache._cache_singleton
        return 0 if cache is None else len(cache._entries)
    except Exception:  # noqa: BLE001
        return None


def mark(name: str, *, clock: Callable[[], float] = time.monotonic) -> None:
    """``name`` happened now, unless it already did. Cheap and never raises: it is called from hot paths.

    A mark that is already set returns on one plain read, before the setting is read or the lock taken: the client
    calls this for every request it finishes, for the life of the process."""
    if name in _marks or name not in MARKS or not enabled():
        return
    try:
        with _lock:
            if name in _marks:
                return
            _marks[name] = max(0.0, clock() - process_start.MONOTONIC)
            if name == "register":
                _notes["rss_peak_register_mb"] = _peak_rss_mb()
    except Exception:  # noqa: BLE001 -- a report must never cost the thing it reports on
        pass


def marked(name: str) -> Optional[float]:
    with _lock:
        return _marks.get(name)


def note(name: str, value: object) -> None:
    """One more field: a number, or one of the caller's own fixed words. Anything else is written as ``-``."""
    if not enabled():
        return
    with _lock:
        _notes[name] = value


def count(name: str, number: int = 1) -> None:
    if not enabled():
        return
    with _lock:
        _counts[name] = _counts.get(name, 0) + int(number)


def settled_by(ask: Optional[Callable[[], Optional[bool]]]) -> None:
    """Who says whether the start has settled. ``ask`` answers True or False, or None to leave it to this module's
    own rule (``QUIET_SECONDS`` after the first answered request)."""
    global _settled
    _settled = ask


def _safe(value: object) -> str:
    if value is None or isinstance(value, bool):
        return "-" if value is None else ("1" if value else "0")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return f"{value:.3f}" if value == value and abs(value) != float("inf") else "-"
    text = str(value)
    return text if _VALUE.fullmatch(text) else "-"


def _index_fields() -> dict:
    try:
        from .permissions_v2 import sharing_readiness

        counts = sharing_readiness.index_counts()
    except Exception:  # noqa: BLE001 -- sharing not loaded, or nothing to count
        counts = None
    if counts is None:
        return {"indexes_total": None, "indexes_proven": None, "indexes_missing": None, "indexes_unproven": None}
    total, proven, missing, unproven = counts
    return {"indexes_total": total, "indexes_proven": proven, "indexes_missing": missing,
            "indexes_unproven": unproven}


def fields(reason: str) -> dict:
    """The report as it stands now, in the line's order."""
    with _lock:
        marks, notes, counts = dict(_marks), dict(_notes), dict(_counts)
    out: dict[str, object] = {"reason": reason}
    for name in MARKS:
        out[name + "_s"] = marks.get(name)
    out["rss_peak_register_mb"] = notes.pop("rss_peak_register_mb", None)
    out["rss_peak_mb"] = _peak_rss_mb()
    out["rss_mb"] = _rss_mb()
    out["cpu_s"] = time.process_time()
    out["torch_loaded"] = "torch" in sys.modules
    out["models_loaded"] = _models_loaded()
    out.update(_index_fields())
    out["builds"] = counts.pop("builds", 0)
    for name in sorted(notes):
        out[name] = notes[name]
    for name in sorted(counts):
        out[name] = counts[name]
    return out


def line(reason: str) -> str:
    return "start_report " + " ".join(f"{name}={_safe(value)}" for name, value in fields(reason).items()
                                      if _NAME.fullmatch(name))


def due(*, started: float, clock: Callable[[], float] = time.monotonic) -> Optional[str]:
    """Why the line is due now (``settled`` or ``deadline``), or None when it is not."""
    now = clock()
    if now - started >= REPORT_AFTER_SECONDS:
        return "deadline"
    ask = _settled
    if ask is not None:
        try:
            answer = ask()
        except Exception:  # noqa: BLE001 -- unknown: this module's own rule below
            answer = None
        if answer is not None:
            return "settled" if answer else None
    answered = marked("first_answer")
    if answered is not None and (now - process_start.MONOTONIC) - answered >= QUIET_SECONDS:
        return "settled"
    return None


def write(reason: str) -> bool:
    """Write the line, once per process. True when this call wrote it."""
    global _written
    if not enabled():
        return False
    with _lock:
        if _written:
            return False
        _written = True
    try:
        logger.info("%s", line(reason))
    except Exception as exc:  # noqa: BLE001 -- class name only
        logger.debug("start report not written (%s)", type(exc).__name__)
    return True


async def watch(*, clock: Callable[[], float] = time.monotonic, sleep=asyncio.sleep) -> None:
    """The app's one task for it: look every ``WATCH_SECONDS`` until the line is due, then write it."""
    if not enabled():
        return
    started = clock()
    while True:
        reason = due(started=started, clock=clock)
        if reason is not None:
            write(reason)
            return
        await sleep(WATCH_SECONDS)


def _reset_for_tests() -> None:
    global _written, _settled
    with _lock:
        _marks.clear()
        _notes.clear()
        _counts.clear()
        _written = False
    _settled = None
