import sqlite3

import pytest

from topos.routines import store
from topos.routines.hops import advance_hop


@pytest.fixture
def journal(tmp_path):
    with sqlite3.connect(tmp_path / "run.db") as db:
        db.row_factory = sqlite3.Row
        owner = dict(engine_id="local", owner_user_id="owner")
        store.create_routine(db, **owner, payload={"id": "routine", "prompt": "@me Summarize topics"})
        store.create_run(db, **owner, routine_id="routine", run_payload={"id": "run"})

        def call(action, **fields):
            return advance_hop(db, run_id="run", engine_id="local", action=action, fields=fields)

        yield db, call


OPEN = dict(signature="a" * 64, effective_prompt="original prompt", started_at="2026-12-15T12:00:00+00:00")
CLAIM = dict(ordinal=0, fingerprint="b" * 64)
RECORD = dict(value="saved answer", routes=[], protected=True)


def test_outstanding_work_is_never_dispatched_twice(journal):
    db, call = journal
    call("open_hops", **OPEN)
    token = call("claim_hop", **CLAIM)["token"]
    reopened = call("open_hops", **{**OPEN, "effective_prompt": "regenerated prompt"})
    assert reopened["effective_prompt"] == OPEN["effective_prompt"]
    assert call("claim_hop", **CLAIM) == {"state": "in_flight"}
    with pytest.raises(ValueError, match="STEP_STILL_EXECUTING"):
        store.update_run(db, "run", {"status": "completed"})
    with pytest.raises(ValueError, match="UNKNOWN_HOP_CLAIM"):
        call("finish_hop", ordinal=0, token="wrong", receipt=RECORD)
    for _ in range(2):
        assert call("finish_hop", ordinal=0, token=token, receipt=RECORD)["state"] == "running"
    assert call("claim_hop", **CLAIM) == {"state": "saved", "receipt": RECORD}
    with pytest.raises(ValueError, match="CONFLICTING_HOP_RECEIPT"):
        call("finish_hop", ordinal=0, token=token, receipt={**RECORD, "value": "changed"})


def test_cancellation_wins_over_late_receipt(journal):
    db, call = journal
    call("open_hops", **OPEN)
    token = call("claim_hop", **CLAIM)["token"]
    store.update_run(db, "run", {"status": "cancelled"})
    assert call("finish_hop", ordinal=0, token=token, receipt=RECORD)["state"] == "cancelled"
    assert call("claim_hop", ordinal=1, fingerprint="c" * 64)["state"] == "cancelled"
    assert store.update_run(db, "run", {"status": "completed"})["status"] == "cancelled"


@pytest.mark.parametrize("mismatch", ["definition", "operation"])
def test_different_inputs_cannot_reuse_receipts(journal, mismatch):
    db, call = journal
    call("open_hops", **OPEN)
    token = call("claim_hop", **CLAIM)["token"]
    call("finish_hop", ordinal=0, token=token, receipt=RECORD)
    if mismatch == "operation":
        result = call("claim_hop", **{**CLAIM, "fingerprint": "c" * 64})
    else:
        result = call("open_hops", **{**OPEN, "signature": "c" * 64})
    assert result == {"state": "failed"}
    assert store.get_run_for_execution(db, "run")["status"] == "failed"
