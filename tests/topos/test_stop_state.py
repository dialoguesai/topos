"""A clean stop and a kill (``topos/stop_state.py``): the record, the bounded checkpoint, and that neither decides
anything.

- the record beside the database: ``unknown`` on a first start, ``clean`` after a clean stop, ``unclean`` after a
  process that never reached its stop; it holds a boolean, a time, a version and one fixed word;
- the checkpoint a clean stop makes: the write-ahead log is empty afterwards; it never spends more than its bound,
  even with a reader holding the log open; a database not in WAL mode is left alone; off with its setting;
- nothing but the app's own startup and shutdown touches the module, and nothing reads the record but the start
  report: a node behaves the same after a clean stop and after a kill;
- the app: a start marks the run as running beside the database it actually has open, its shutdown marks it clean
  and truncates that database's log, and a connection with no file behind it is left alone.
"""
from __future__ import annotations

import ast
import json
import sqlite3
import time
from pathlib import Path

import pytest

from topos import start_report, stop_state

PACKAGE = Path(stop_state.__file__).resolve().parent


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.delenv(stop_state.ENV, raising=False)
    start_report._reset_for_tests()
    yield
    start_report._reset_for_tests()


def wal_database(path: Path, rows: int = 400):
    """A database in WAL mode with something in its log, and the connection that keeps the log from being folded
    back when the writer closes."""
    keeper = sqlite3.connect(path)
    keeper.execute("PRAGMA journal_mode=WAL")
    keeper.execute("PRAGMA wal_autocheckpoint=0")
    keeper.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
    keeper.executemany("INSERT INTO notes (body) VALUES (?)", [("x" * 200,) for _ in range(rows)])
    keeper.commit()
    return keeper


def wal_size(path: Path) -> int:
    wal = Path(str(path) + "-wal")
    return wal.stat().st_size if wal.exists() else 0


def reported() -> str:
    return dict(part.split("=", 1) for part in start_report.line("settled").split(" ")[1:])["last_stop"]


# -- the record ---------------------------------------------------------------------------------------------------

def test_a_first_start_is_unknown_a_clean_stop_is_clean_and_a_kill_is_unclean(tmp_path):
    database = tmp_path / "node.db"
    database.write_bytes(b"")
    assert stop_state.at_start(database) == "unknown" and reported() == "unknown"
    assert json.loads(stop_state.path_for(database).read_text())["clean"] is False       # this run: running
    assert stop_state.at_clean_stop("idle_sleep", database)["recorded"] is True
    assert stop_state.at_start(database) == "clean" and reported() == "clean"
    # ...and that run is killed: it never reaches its stop, so the next start finds "running".
    assert stop_state.at_start(database) == "unclean" and reported() == "unclean"


def test_the_record_holds_a_boolean_a_time_a_version_and_one_fixed_word(tmp_path):
    database = tmp_path / "node.db"
    database.write_bytes(b"")
    stop_state.mark_clean(database, reason="the owner closed the lid at 14:02", now=1_000_000.7)
    record = json.loads(stop_state.path_for(database).read_text())
    assert set(record) == {"clean", "at", "reason", "version"}
    assert record["clean"] is True and record["at"] == 1_000_000 and record["reason"] == "stopping"
    stop_state.mark_clean(database, reason="idle_sleep", now=1.0)
    assert json.loads(stop_state.path_for(database).read_text())["reason"] == "idle_sleep"
    assert (stop_state.path_for(database).stat().st_mode & 0o777) == 0o600


@pytest.mark.parametrize("content", ["", "not json", "[]", '{"clean": "yes"}'])
def test_a_record_that_cannot_be_read_is_unknown(tmp_path, content):
    database = tmp_path / "node.db"
    stop_state.path_for(database).write_text(content)
    assert stop_state.last_stop(database) == "unknown"


def test_with_no_database_nothing_is_read_written_or_checkpointed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert stop_state.at_start(None) == "unknown" and reported() == "unknown"
    assert stop_state.at_clean_stop("signal", None) == {"recorded": False}
    assert stop_state.database_of(sqlite3.connect(":memory:")) is None
    assert not list(tmp_path.iterdir())


# -- the checkpoint -----------------------------------------------------------------------------------------------

def test_a_clean_stop_leaves_the_write_ahead_log_empty(tmp_path):
    database = tmp_path / "node.db"
    keeper = wal_database(database)
    try:
        assert wal_size(database) > 50_000
        outcome = stop_state.at_clean_stop("signal", database)
        assert outcome["recorded"] is True and outcome["truncated"] is True and outcome["busy"] is False
        assert wal_size(database) == 0
        assert keeper.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 400      # nothing lost
    finally:
        keeper.close()
    assert stop_state.last_stop(database) == "clean"


def test_the_checkpoint_never_spends_more_than_its_bound_when_a_reader_holds_the_log(tmp_path):
    database = tmp_path / "node.db"
    keeper = wal_database(database)
    reader = sqlite3.connect(database)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM notes").fetchone()                      # a snapshot, held open
        keeper.executemany("INSERT INTO notes (body) VALUES (?)", [("y" * 200,) for _ in range(50)])
        keeper.commit()                                                             # frames past that snapshot
        started = time.monotonic()
        outcome = stop_state.checkpoint(database, seconds=0.3)
        assert time.monotonic() - started < 1.5
        assert outcome["truncated"] is False and outcome["busy"] is True
        assert reader.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 400      # the reader's view is intact
    finally:
        reader.close()
        keeper.close()
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0] == 450


def test_a_database_that_is_not_in_wal_mode_is_left_alone(tmp_path):
    database = tmp_path / "node.db"
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
    assert stop_state.checkpoint(database)["truncated"] is False


def test_off_the_stop_is_still_recorded_and_the_log_is_not_touched(tmp_path, monkeypatch):
    monkeypatch.setenv(stop_state.ENV, "off")
    database = tmp_path / "node.db"
    keeper = wal_database(database)
    try:
        before = wal_size(database)
        outcome = stop_state.at_clean_stop("signal", database)
        assert outcome == {"recorded": True} and wal_size(database) == before
    finally:
        keeper.close()
    assert stop_state.last_stop(database) == "clean"


def test_with_the_start_report_off_no_record_is_read_or_written(tmp_path, monkeypatch):
    """The report is the record's only reader, so the record follows the report's switch."""
    monkeypatch.setenv(start_report.ENV, "off")
    database = tmp_path / "node.db"
    keeper = wal_database(database)
    try:
        assert stop_state.at_start(database) == "unknown"
        assert not stop_state.path_for(database).exists()
        outcome = stop_state.at_clean_stop("signal", database)
        assert outcome["recorded"] is False and outcome["truncated"] is True   # the checkpoint has its own switch
        assert not stop_state.path_for(database).exists()
        monkeypatch.setenv(stop_state.ENV, "off")                              # both off: nothing at all
        keeper.execute("INSERT INTO notes (body) VALUES ('z')")
        keeper.commit()
        before = wal_size(database)
        assert stop_state.at_clean_stop("signal", database) == {"recorded": False}
        assert wal_size(database) == before and not stop_state.path_for(database).exists()
    finally:
        keeper.close()


# -- it decides nothing -------------------------------------------------------------------------------------------

def test_only_the_apps_startup_and_shutdown_use_the_module_and_only_for_these_two_calls():
    """A node must behave the same after a clean stop and after a kill. The record can only make a difference if
    something reads it, so this holds the readers to none: outside the module itself, the package mentions it in
    ``app.py`` alone, and there only to call ``database_of``, ``at_start`` and ``at_clean_stop``. ``at_start``
    hands the word to the start report and returns it to a caller that drops it."""
    used: dict = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        if path == Path(stop_state.__file__).resolve():
            continue
        tree = ast.parse(path.read_text("utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "stop_state":
                used.setdefault(str(path.relative_to(PACKAGE)), set()).add(node.attr)
            if isinstance(node, ast.ImportFrom) and node.module and node.module.endswith("stop_state"):
                used.setdefault(str(path.relative_to(PACKAGE)), set()).update(alias.name for alias in node.names)
    assert used == {"app.py": {"database_of", "at_start", "at_clean_stop"}}
    app = ast.parse((PACKAGE / "app.py").read_text("utf-8"))
    for node in ast.walk(app):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "at_start"
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "stop_state"):
            parent = next(candidate for candidate in ast.walk(app)
                          if node in list(ast.iter_child_nodes(candidate)))
            assert isinstance(parent, ast.Expr), "the word at_start returns must not be kept or branched on"


# -- the app -------------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_app_marks_its_run_and_a_clean_shutdown_truncates_the_log_of_the_database_it_has_open(
        monkeypatch, tmp_path):
    from topos import app as app_module
    from topos.config.settings import settings
    from topos.core import state
    from topos.testing.lifespan import LifespanManager

    class Client:
        def __init__(self, control_plane_url, api_key, handler, verify_ssl=True):
            pass

        def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        async def send_message(self, message) -> None:
            pass

        def set_device_info_snapshot(self, payload) -> None:
            pass

    database = tmp_path / "engine.db"
    monkeypatch.setattr(settings, "control_plane_url", "ws://example.test/ws/engine", raising=False)
    monkeypatch.setattr(settings, "topos_database_path", str(database))
    monkeypatch.setattr(app_module, "ControlPlaneClient", Client, raising=True)
    record = stop_state.path_for(database)
    async with LifespanManager(app_module.app):
        assert state.stop_record_database is not None
        assert Path(state.stop_record_database).resolve() == database.resolve()
        assert json.loads(record.read_text())["clean"] is False               # running
        assert reported() == "unknown"                                        # a first start
    assert json.loads(record.read_text())["clean"] is True
    assert state.stop_record_database is None
    assert wal_size(database) == 0
    start_report._reset_for_tests()
    async with LifespanManager(app_module.app):
        assert reported() == "clean"
