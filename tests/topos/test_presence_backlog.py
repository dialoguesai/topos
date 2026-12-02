"""The heartbeat and register say how much work the node still has in hand (PRD_TOPOS_ASLEEP_STATE §4.7).

The owner's app shows "catching up" until the number the control plane adds up from ``payload.backlog`` (and its own
inbox count) reaches zero. The node's part is counts from memory: what each pipeline lane's claim last counted queued
and what is running now, split into the jobs that bring records in and every other job. Nothing is queried, and a
count that cannot be read is left out without failing the heartbeat.
"""
from __future__ import annotations

import pytest

from topos.engine import registration
from topos.permissions_v2 import sharing_readiness
from topos.pipeline import job_runner


@pytest.fixture(autouse=True)
def _fresh_counters():
    sharing_readiness.reset()
    yield
    sharing_readiness.reset()


@pytest.mark.parametrize("build", [registration.build_engine_heartbeat_message,
                                   registration.build_engine_register_message])
def test_both_presence_messages_carry_the_backlog_as_counts(build):
    assert build()["payload"]["backlog"] == {"ingestion": 0, "jobs": 0}
    sharing_readiness.note_queued("pipeline", {"inbox_deferred_enrichment": 7, "file_ingestion": 2,
                                               "enrichment_process_source": 3})
    sharing_readiness.note_queued("pipeline-long", {job_runner.LOCAL_SYNC_KIND: 1})
    sharing_readiness.note_queued("pipeline-catchup", {"local_sync_embeddings_catchup": 4})
    with sharing_readiness.job_running("inbox_deferred_enrichment"), sharing_readiness.job_running("topic_consolidation"):
        backlog = build()["payload"]["backlog"]
        # Queued and running, the two groups apart and never the same job twice: the control plane adds them up.
        assert backlog == {"ingestion": 7 + 2 + 1 + 1, "jobs": 3 + 4 + 1}
    assert build()["payload"]["backlog"] == {"ingestion": 10, "jobs": 7}
    assert all(type(value) is int and value >= 0 for value in backlog.values())
    assert set(backlog) == set(registration.BACKLOG_SOURCES)   # names of counts; no kind, source or id


def test_a_count_that_cannot_be_read_is_left_out_and_the_heartbeat_still_goes(monkeypatch):
    sharing_readiness.note_queued("pipeline", {"enrichment_process_source": 3})

    def broken():
        raise RuntimeError("no counters")

    monkeypatch.setitem(registration.BACKLOG_SOURCES, "ingestion", broken)
    message = registration.build_engine_heartbeat_message()
    assert message["type"] == "engine_heartbeat" and message["payload"]["status"] == "connected"
    assert message["payload"]["backlog"] == {"jobs": 3}

    monkeypatch.setitem(registration.BACKLOG_SOURCES, "jobs", lambda: -1)   # not a count
    monkeypatch.setitem(registration.BACKLOG_SOURCES, "ingestion", lambda: "many")
    payload = registration.build_engine_heartbeat_message()["payload"]
    # None could be read: the key is left out, so "not said" is not mistaken for zero.
    assert "backlog" not in payload and payload["status"] == "connected"
    assert "backlog" not in registration.build_engine_register_message()["payload"]


def test_the_backlog_is_read_from_memory_only(monkeypatch):
    """No database is asked: with every way to a connection refused, the counts still come."""
    import sqlite3

    import topos.core.state as state

    def refused(*_a, **_k):
        raise AssertionError("the heartbeat's backlog opened the database")

    monkeypatch.setattr(state, "get_db_connection", refused)
    monkeypatch.setattr(sqlite3, "connect", refused)
    sharing_readiness.note_queued("pipeline", {"file_ingestion": 5})
    assert registration.backlog() == {"ingestion": 5, "jobs": 0}


def test_the_kinds_counted_as_ingestion_are_kinds_the_pipeline_runs():
    """A renamed kind must not silently move from one count to the other."""
    assert job_runner.INGESTION_KINDS <= set(job_runner.EXECUTORS)
    assert job_runner.INGESTION_KINDS == {"file_ingestion", "inbox_deferred_enrichment", "local_sync"}


def test_in_hand_adds_up_a_kind_queued_on_two_lanes_and_counts_the_indexes_owed(tmp_path):
    sharing_readiness.note_queued("pipeline", {"a": 2})
    sharing_readiness.note_queued("pipeline-long", {"a": 3, "b": 1})
    sharing_readiness.backlog_pass(True)
    with sharing_readiness.job_running("b"):
        assert sharing_readiness.in_hand() == ({"a": 5, "b": 1}, {"b": 1}, True, 0)
    sharing_readiness.backlog_pass(False)
    assert sharing_readiness.in_hand() == ({"a": 5, "b": 1}, {}, False, 0)   # the grants are not known yet: 0 owed
    sharing_readiness.note_grants(tmp_path, ["grant-1", "grant-2"])
    assert sharing_readiness.in_hand()[3] == 2                               # none proven served
    sharing_readiness.note_served(tmp_path, "grant-1")
    assert sharing_readiness.in_hand()[3] == 1
    sharing_readiness.note_served(tmp_path, "grant-2")
    assert sharing_readiness.in_hand()[3] == 0
    # The heartbeat's backlog is the owner's own data catching up: an index owed is not in it.
    sharing_readiness.note_unserved(tmp_path, "grant-2")
    sharing_readiness.note_queued("pipeline", {})
    sharing_readiness.note_queued("pipeline-long", {})
    assert registration.backlog() == {"ingestion": 0, "jobs": 0}
