"""The start report (``topos/start_report.py``): one log line per start, seconds, megabytes and counts only.

Pinned here:

- a mark keeps its first time; an unknown mark, and every call with the report off, does nothing;
- the line carries every field, and nothing in it can be an id, a path or a name: a value that is not a number or
  one short lower-case word is written as ``-``;
- when it is due (the deadline; ten quiet seconds after the first answered request; or whoever ``settled_by`` names);
- it is written once per process;
- where the marks and counts come from: the control-plane client (the first ``engine_register``, the first request
  somebody made that finished), an index build, and ``sharing_readiness.index_counts``.
"""
from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

import pytest

from topos import process_start, start_report
from topos.control_plane_client import ControlPlaneClient
from topos.permissions_v2 import sharing_readiness

FIELD = re.compile(r"[a-z][a-z0-9_]*=(?:-|-?[0-9]+(?:\.[0-9]+)?|[a-z][a-z0-9_]{0,23})")
#: The clock's origin for every test here, pinned in ``_fresh``: these tests assert at exact boundaries ("not at
#: 70.9 s, at 71.0 s"), and on the process's real start time, an arbitrary fraction, two times that are 120 s
#: apart subtract to 120 on one run and to 119.99999999999999 on the next (tests/topos/test_start_gate.py).
ORIGIN = 1_000.0


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.delenv(start_report.ENV, raising=False)
    monkeypatch.setattr(process_start, "MONOTONIC", ORIGIN)
    start_report._reset_for_tests()
    sharing_readiness.reset()
    yield
    start_report._reset_for_tests()
    sharing_readiness.reset()


def _at(seconds: float):
    return lambda: process_start.MONOTONIC + seconds


def test_a_mark_keeps_its_first_time_and_an_unknown_one_is_ignored():
    start_report.mark("register", clock=_at(3.25))
    start_report.mark("register", clock=_at(9.0))
    start_report.mark("something_else", clock=_at(1.0))
    assert start_report.marked("register") == pytest.approx(3.25)
    assert start_report.marked("something_else") is None


def test_a_mark_that_is_set_returns_before_it_reads_the_setting_or_takes_the_lock(monkeypatch):
    """The client calls ``mark("first_answer")`` for every request it finishes, for the life of the process."""
    start_report.mark("first_answer", clock=_at(1.5))

    def never(*_args, **_kwargs):
        raise AssertionError("a set mark must return on one plain read")

    class Refuses:
        __enter__ = __exit__ = never

    with monkeypatch.context() as patch:
        patch.setattr(start_report, "enabled", never)
        patch.setattr(start_report, "_lock", Refuses())
        start_report.mark("first_answer", clock=_at(9.0))
    assert start_report.marked("first_answer") == pytest.approx(1.5)


def test_off_marks_counts_and_writes_nothing(monkeypatch, caplog):
    monkeypatch.setenv(start_report.ENV, "off")
    start_report.mark("register", clock=_at(3.0))
    start_report.count("builds")
    start_report.note("gate", "on")
    assert start_report.marked("register") is None
    with caplog.at_level(logging.INFO, logger="topos.start_report"):
        assert start_report.write("settled") is False
        asyncio.run(start_report.watch())
    assert not [record for record in caplog.records if record.name == "topos.start_report"]


def test_the_line_has_every_field_and_only_numbers_and_fixed_words():
    start_report.mark("database_open", clock=_at(2.047))
    start_report.mark("register", clock=_at(3.105))
    start_report.count("builds", 2)
    start_report.note("gate", "on")
    start_report.note("leak_path", "/Users/somebody/.topos/database.db")
    start_report.note("leak_id", "grant-0123456789abcdef0123456789abcdef")
    start_report.note("leak_text", "Two Words")
    start_report.note("Bad Name", 1)
    line = start_report.line("settled")
    head, *parts = line.split(" ")
    assert head == "start_report"
    assert all(FIELD.fullmatch(part) for part in parts), line
    values = dict(part.split("=", 1) for part in parts)
    for name in ("reason", "database_open_s", "database_ready_s", "register_s", "first_answer_s",
                 "rss_peak_register_mb", "rss_peak_mb", "rss_mb", "cpu_s", "indexes_total", "indexes_proven",
                 "indexes_missing", "indexes_unproven", "builds"):
        assert name in values, name
    assert values["reason"] == "settled"
    assert values["database_open_s"] == "2.047" and values["register_s"] == "3.105"
    assert values["first_answer_s"] == "-" and values["builds"] == "2" and values["gate"] == "on"
    assert values["leak_path"] == "-" and values["leak_id"] == "-" and values["leak_text"] == "-"
    assert "Bad" not in line and "/" not in line and "grant-" not in line


def test_due_at_the_deadline_and_ten_quiet_seconds_after_the_first_answer():
    started = process_start.MONOTONIC + 5.0
    assert start_report.due(started=started, clock=_at(60.0)) is None
    start_report.mark("first_answer", clock=_at(61.0))
    assert start_report.due(started=started, clock=_at(70.9)) is None
    assert start_report.due(started=started, clock=_at(71.0)) == "settled"
    start_report._reset_for_tests()
    assert start_report.due(started=started, clock=_at(124.9)) is None
    assert start_report.due(started=started, clock=_at(125.0)) == "deadline"


def test_whoever_settled_by_names_decides_and_none_leaves_it_to_the_quiet_rule():
    started = process_start.MONOTONIC
    start_report.mark("first_answer", clock=_at(1.0))
    start_report.settled_by(lambda: False)
    assert start_report.due(started=started, clock=_at(60.0)) is None       # not settled, whatever was answered
    start_report.settled_by(lambda: True)
    assert start_report.due(started=started, clock=_at(2.0)) == "settled"
    start_report.settled_by(lambda: None)
    assert start_report.due(started=started, clock=_at(2.0)) is None
    assert start_report.due(started=started, clock=_at(11.0)) == "settled"
    start_report.settled_by(lambda: False)
    assert start_report.due(started=started, clock=_at(120.0)) == "deadline"  # the deadline holds regardless


def test_the_watcher_writes_one_line_and_a_second_write_does_nothing(caplog):
    now = [process_start.MONOTONIC + 1.0]

    async def sleep(seconds):
        now[0] += seconds

    start_report.mark("first_answer", clock=lambda: now[0])
    with caplog.at_level(logging.INFO, logger="topos.start_report"):
        asyncio.run(start_report.watch(clock=lambda: now[0], sleep=sleep))
        assert start_report.write("deadline") is False
    lines = [record.getMessage() for record in caplog.records if record.name == "topos.start_report"]
    assert len(lines) == 1 and lines[0].startswith("start_report reason=settled ")
    assert now[0] - process_start.MONOTONIC == pytest.approx(11.0)


def test_index_counts_are_memory_and_a_stat_per_file(tmp_path):
    assert sharing_readiness.index_counts() is None            # the grants are not known yet
    names = {grant: sharing_readiness._name(grant) for grant in ("grant-a", "grant-b", "grant-c")}
    (tmp_path / names["grant-a"]).write_bytes(b"x")
    (tmp_path / names["grant-b"]).write_bytes(b"x")
    sharing_readiness.note_grants(tmp_path, list(names))
    sharing_readiness.note_served(tmp_path, "grant-a")
    assert sharing_readiness.index_counts() == (3, 1, 1, 1)    # total, proven, no file, a file not proven yet
    values = dict(part.split("=", 1) for part in start_report.line("settled").split(" ")[1:])
    assert (values["indexes_total"], values["indexes_proven"], values["indexes_missing"],
            values["indexes_unproven"]) == ("3", "1", "1", "1")


def _client() -> ControlPlaneClient:
    async def nothing(_message):
        return None

    return ControlPlaneClient(control_plane_url="wss://cp.example/ws/engine", api_key="k", handler=nothing)


def test_the_client_marks_the_first_register_it_gets_out(monkeypatch):
    client = _client()

    async def sent(_ws, _message):
        return True

    monkeypatch.setattr(client, "_send_ws_json", sent)
    asyncio.run(client._send_presence(object(), {"type": "engine_heartbeat", "payload": {}}))
    assert start_report.marked("register") is None
    asyncio.run(client._send_presence(object(), {"type": "engine_register", "payload": {}}))
    assert start_report.marked("register") is not None


def test_the_client_marks_the_first_answered_request_but_not_a_fast_lane_read():
    client = _client()

    async def run():
        fast = asyncio.ensure_future(asyncio.sleep(0))
        asked = asyncio.ensure_future(asyncio.sleep(0))
        client._inbound_tasks.update({fast, asked})
        client._fast_inbound_tasks.add(fast)
        await asyncio.gather(fast, asked)
        client._on_inbound_task_done(fast)
        assert start_report.marked("first_answer") is None
        client._on_inbound_task_done(asked)
        assert start_report.marked("first_answer") is not None

    asyncio.run(run())


def test_every_index_build_is_counted(monkeypatch, tmp_path):
    from topos.permissions_v2.search_index import SearchIndexService

    service = object.__new__(SearchIndexService)
    service.root = Path(tmp_path)
    monkeypatch.setattr(service, "_rebuild_now", lambda grant_id, now=None: {"state": "ready", "member_count": 0})
    service._rebuild("grant-a")
    service._rebuild("grant-b")
    assert "builds=2" in start_report.line("settled").split(" ")
