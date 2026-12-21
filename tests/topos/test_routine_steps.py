"""Crash/cancellation boundaries using the real SQLite run store and independent connections."""
import json
import multiprocessing
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from topos.routines import store
from topos.routines.steps import advance

OWNER = dict(owner_user_id="owner", engine_id="local")


def connect(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "steps.sqlite"
    conn = connect(path)
    routine = {"id": "r", "prompt": "Extract the approved state.", "shared_worker_steps": ["one", "two", "three"],
               "llm_config": {"provider": "ollama", "model": "local-model"},
               "targets": [{"deployment_profile": "local"}], "output_config": {"destination": "run_history"}}
    store.create_routine(conn, **OWNER, payload=routine)
    store.create_run(conn, **OWNER, routine_id="r", run_payload={"id": "run"})
    conn.close()
    return path


def step(conn, action, **kwargs):
    return advance(conn, run_id="run", engine_id="local", action=action, **kwargs)


def worker(path, crash, boundary):
    conn = connect(path)
    while (job := step(conn, "claim"))["state"] == "claimed":
        i = job["ordinal"]
        with path.with_suffix(".ledger").open("a") as io:
            io.write(json.dumps([i, job["prompt"], job["token"]]) + "\n")
            io.flush()
            os.fsync(io.fileno())
        if i == boundary and crash == "unacknowledged":
            os._exit(71)
        step(conn, "finish", token=job["token"], output=f"result {i}")
        if i == boundary and crash == "committed":
            os._exit(72)
    conn.close()


def start(path, crash=None, boundary=None):
    proc = multiprocessing.get_context("spawn").Process(target=worker, args=(path, crash, boundary))
    proc.start()
    proc.join(30)
    assert not proc.is_alive()
    return proc.exitcode


def ledger(db):
    return [json.loads(row) for row in db.with_suffix(".ledger").read_text().splitlines()]


@pytest.mark.parametrize("boundary", [0, 1, 2])
def test_crash_after_commit_and_resume(db, boundary):
    assert start(db, "committed", boundary) == 72
    assert start(db) == 0
    calls = ledger(db)
    assert [call[0] for call in calls] == [0, 1, 2]
    assert len({call[2] for call in calls}) == 3
    row = store.get_run_for_execution(connect(db), "run")
    assert row["status"] == "completed"
    assert row["result"]["summary"] == "result 0\nresult 1\nresult 2"


def test_unknown_provider_outcome_is_never_redispatched(db):
    assert start(db, "unacknowledged", 1) == 71
    assert start(db) == 0
    assert [r[0] for r in ledger(db)] == [0, 1]
    assert step(connect(db), "claim") == {"state": "in_flight"}


def test_cancel_while_offline(db):
    assert start(db, "committed", 0) == 72
    store.update_run(connect(db), "run", {"status": "cancelled"})
    assert start(db) == 0
    assert len(ledger(db)) == 1


def test_atomic_claim_and_cancel_while_generating(db):
    with ThreadPoolExecutor(2) as pool:
        receipts = list(pool.map(lambda _: step(connect(db), "claim"), range(2)))
    assert sorted(r["state"] for r in receipts) == ["claimed", "in_flight"]
    token = next(r["token"] for r in receipts if r["state"] == "claimed")
    conn = connect(db)
    store.update_run(conn, "run", {"status": "cancelled"})
    for _ in range(2):
        assert step(conn, "finish", token=token, output="one") == {"state": "cancelled"}
    assert step(conn, "claim") == {"state": "cancelled"}
    assert store.update_run(conn, "run", {"status": "running"})["status"] == "cancelled"
    with pytest.raises(ValueError, match="CONFLICT"):
        step(conn, "finish", token=token, output="different")


def test_definition_change_and_wrong_engine(db):
    conn = connect(db)
    with pytest.raises(ValueError, match="NOT_FOUND"):
        advance(conn, run_id="run", engine_id="other", action="claim")
    store.patch_routine(conn, owner_user_id="owner", routine_id="r", payload={"shared_worker_steps": ["changed"]})
    assert step(conn, "claim") == {"state": "failed"}


@pytest.mark.parametrize("patch", [
    {"targets": [{"deployment_profile": "hosted"}]}, {"save_to_topos": True},
    {"output_config": {"destination": "run_history", "notify_on_failure": True}},
    {"output_config": {"destination": "run_history", "recipients": ["someone"]}},
])
def test_reject_unsafe_plans(db, patch):
    with pytest.raises(ValueError, match="INVALID_SHARED_WORKER_PLAN"):
        store.patch_routine(connect(db), owner_user_id="owner", routine_id="r", payload=patch)


def test_late_receipt_can_resume_uncertain_step(db):
    assert start(db, "unacknowledged", 1) == 71
    conn = connect(db)
    assert step(conn, "claim")["state"] == "in_flight"
    # Independent worker eventually delivers the result for its original claim.
    token = ledger(db)[1][2]
    step(conn, "finish", token=token, output="result 1")
    assert start(db) == 0
    assert [r[0] for r in ledger(db)] == [0, 1, 2]
    assert store.get_run_for_execution(conn, "run")["status"] == "completed"
