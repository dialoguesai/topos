"""Whether the last stop was clean, and the one thing a clean stop does for the next start.

**A kill is always safe; a clean stop is only faster.** Nothing this module writes is trusted by the next start:
what a node owes is on disk when it is queued, an index answers only when it is proven at the request, a job left
running is requeued. A clean stop adds two things, after the writers have stopped:

1. **A checkpoint** that folds the database's write-ahead log back into the database and truncates it
   (``checkpoint``), bounded to ``CHECKPOINT_SECONDS``. Nothing checkpointed at stop before: a node with a 3.2 GiB
   database carried a 131 MiB log (measured 1 Dec 2026), which the next process opens and reads through. Off with
   ``TOPOS_STOP_CHECKPOINT=off``. The bound is real: SQLite's own wait for a busy database is capped at the
   bound, and a checkpoint still copying when it passes is interrupted, which leaves a valid, shorter log.

2. **A record** beside the database, ``stop-state.json``: ``{"clean", "at", "reason", "version"}``. A start reads
   it for one word in the start report (``last_stop``: ``clean``, ``unclean``, or ``unknown`` on a first start),
   then writes ``clean: false`` for its own run, so a process that is killed leaves that behind.

   **It is never an input to a decision.** The only reader is ``at_start`` below, for the report. A node behaves
   identically after a clean stop and after a kill; ``tests/topos/test_stop_state.py`` reads the package's source
   to hold that. Because the report is its only reader, the record follows the report's switch: with
   ``TOPOS_START_REPORT=off`` it is neither read nor written, so with that and ``TOPOS_STOP_CHECKPOINT`` both off
   this module does nothing at all.

The record holds a boolean, a time, the node's version and one of a few fixed words.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger("topos.stop_state")

FILE = "stop-state.json"
ENV = "TOPOS_STOP_CHECKPOINT"
_OFF = frozenset({"0", "false", "off", "no"})
#: The most a clean stop spends on the checkpoint.
CHECKPOINT_SECONDS = 2.0
#: The reasons a record may carry; anything else is written as ``stopping``.
REASONS = frozenset({"stopping", "idle_sleep", "signal", "app_shutdown", "system_sleep", "update"})


def checkpoint_enabled() -> bool:
    return os.environ.get(ENV, "").strip().lower() not in _OFF


def record_enabled() -> bool:
    """The record exists for the start report alone, so it is kept only while the report is on."""
    from . import start_report

    return start_report.enabled()


def path_for(database) -> Path:
    return Path(database).parent / FILE


def database_of(conn) -> Optional[Path]:
    """The file a connection has open as its main database; None for an in-memory one or when it cannot be told.

    The record and the checkpoint are about the database this process actually opened, never about "the database
    this machine usually serves": a process handed another connection (a test, a tool) must leave that one alone."""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
        found = next((row[2] for row in rows if row[1] == "main"), "")
        return Path(found) if found else None
    except Exception:  # noqa: BLE001 -- no database: nothing to record or checkpoint
        return None


def _version() -> str:
    try:
        from .__version__ import __version__

        return str(__version__)
    except Exception:  # noqa: BLE001
        return "unknown"


def _write(path: Path, record: dict) -> None:
    temporary = path.with_name("." + FILE + "." + os.urandom(6).hex())
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True))
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def last_stop(database) -> str:
    """``clean``, ``unclean`` or ``unknown`` (no record: a first start, or one from before this module)."""
    try:
        record = json.loads(path_for(database).read_text("utf-8"))
    except (OSError, ValueError):
        return "unknown"
    if not isinstance(record, dict) or not isinstance(record.get("clean"), bool):
        return "unknown"
    return "clean" if record["clean"] else "unclean"


def mark_running(database, *, now: Optional[float] = None) -> None:
    _write(path_for(database), {"clean": False, "at": int(time.time() if now is None else now),
                                "reason": "running", "version": _version()})


def mark_clean(database, *, reason: str = "stopping", now: Optional[float] = None) -> None:
    _write(path_for(database), {"clean": True, "at": int(time.time() if now is None else now),
                                "reason": reason if reason in REASONS else "stopping", "version": _version()})


def at_start(database) -> str:
    """App startup: say in the start report how the last run ended, then mark this run as running. Never raises;
    returns the word it reported. With no database (None) nothing is read or written."""
    word = "unknown"
    try:
        if database is None or not record_enabled() or not Path(database).parent.is_dir():
            return word
        word = last_stop(database)
        mark_running(database)
    except Exception as exc:  # noqa: BLE001 -- class name only; a record is never worth a failed start
        logger.debug("stop record not read or written at start (%s)", type(exc).__name__)
    finally:
        try:
            from . import start_report

            start_report.note("last_stop", word)
        except Exception:  # noqa: BLE001
            pass
    return word


def checkpoint(database, *, seconds: float = CHECKPOINT_SECONDS) -> dict:
    """Fold the write-ahead log into the database and truncate it, spending at most about ``seconds``.

    Returns ``{"truncated", "busy", "seconds"}``: whether the log is empty now, whether SQLite reported the database
    busy, and how long it took. On its own connection, opened for this and closed after. A database that is not in
    WAL mode is left alone. Never raises."""
    started = time.monotonic()
    result = {"truncated": False, "busy": False, "seconds": 0.0}
    conn = None
    timer = None
    try:
        conn = sqlite3.connect(str(database), timeout=max(0.0, seconds), check_same_thread=False)
        conn.execute(f"PRAGMA busy_timeout={int(max(0.0, seconds) * 1000)}")
        if str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
            return result
        # The busy wait is capped above; the copy itself has no limit of its own, so it is interrupted at the bound.
        # An interrupted checkpoint has moved the frames it reached and leaves the rest in a valid log.
        timer = threading.Timer(max(0.05, seconds), conn.interrupt)
        timer.daemon = True
        timer.start()
        busy, _log_frames, _moved = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        result["busy"] = bool(busy)
        result["truncated"] = not busy
    except sqlite3.Error as exc:
        logger.debug("checkpoint at stop not completed (%s)", type(exc).__name__)
        result["busy"] = True
    except Exception as exc:  # noqa: BLE001 -- class name only
        logger.debug("checkpoint at stop skipped (%s)", type(exc).__name__)
    finally:
        if timer is not None:
            timer.cancel()
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        result["seconds"] = time.monotonic() - started
    return result


def at_clean_stop(reason: str, database) -> dict:
    """The last step of a clean stop, after the writers have stopped: the checkpoint (unless switched off), then
    the record. Blocking, at most about ``CHECKPOINT_SECONDS``: call it off the event loop. Never raises. With no
    database (None) nothing is done."""
    outcome: dict = {"recorded": False}
    try:
        if database is None or not Path(database).exists():
            return outcome
        if checkpoint_enabled():
            outcome.update(checkpoint(database))
            logger.info("checkpoint at stop: truncated=%s busy=%s in %.2fs", outcome["truncated"], outcome["busy"],
                        outcome["seconds"])
        if record_enabled():
            mark_clean(database, reason=reason)
            outcome["recorded"] = True
    except Exception as exc:  # noqa: BLE001 -- class name only; a stop goes on whatever happens here
        logger.debug("clean stop not recorded (%s)", type(exc).__name__)
    return outcome
