"""Node-owned checkpoints for the native routine executor's existing operations."""

import json
import re
from datetime import datetime, timezone
from uuid import uuid4

from ..storage.db.write_gate import batched_writes


def advance_hop(conn, *, engine_id, run_id, action, fields):
    with batched_writes(conn):
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status,payload_json FROM routine_runs WHERE id=? AND engine_id=?", (run_id, engine_id)
        ).fetchone()
        if row is None:
            raise ValueError("RUN_NOT_FOUND")
        status, raw = row
        run = json.loads(raw)
        progress = run.get("shared_worker") or {}
        now = datetime.now(timezone.utc).isoformat()

        def text_field(name):
            value = fields.get(name)
            if not isinstance(value, str):
                raise ValueError("INVALID_HOP_FIELD")
            return value

        def save(state):
            run.update(status=state, updated_at=now)
            conn.execute(
                "UPDATE routine_runs SET status=?,payload_json=?,updated_at=? WHERE id=?",
                (state, json.dumps(run), now, run_id),
            )

        def mismatch():
            run.update(error="Routine inputs changed during checkpoint recovery", completed_at=now)
            save("failed")
            return {"state": "failed"}

        if action == "open_hops":
            if status not in ("queued", "running", "waiting_for_engine"):
                return {"state": status}
            signature = text_field("signature")
            if not re.fullmatch("[0-9a-f]{64}", signature):
                raise ValueError("INVALID_HOP_SIGNATURE")
            if progress:
                if progress.get("mode") != "native":
                    raise ValueError("INCOMPATIBLE_STEP_MODE")
                if progress["signature"] != signature:
                    return mismatch()
                return {
                    "state": "ready",
                    "effective_prompt": run["effective_prompt"],
                    "started_at": run["started_at"],
                }
            if status == "running":
                return {"state": "in_flight"}
            run["shared_worker"] = {
                "mode": "native",
                "phase": "ready",
                "completed": 0,
                "signature": signature,
            }
            run.update(effective_prompt=text_field("effective_prompt"), started_at=text_field("started_at"))
            save("running")
            return {
                "state": "ready",
                "effective_prompt": run["effective_prompt"],
                "started_at": run["started_at"],
            }

        if progress.get("mode") != "native":
            raise ValueError("RUN_HAS_NO_HOP_JOURNAL")
        ordinal = fields.get("ordinal")
        if type(ordinal) is not int or ordinal < 0:
            raise ValueError("INVALID_HOP_ORDINAL")
        receipt = conn.execute(
            "SELECT fingerprint,token,receipt FROM routine_hop_receipts WHERE run_id=? AND ordinal=?",
            (run_id, ordinal),
        ).fetchone()
        if action == "claim_hop":
            if status != "running":
                return {"state": status}
            fingerprint = text_field("fingerprint")
            if not re.fullmatch("[0-9a-f]{64}", fingerprint):
                raise ValueError("INVALID_HOP_SIGNATURE")
            if receipt is not None:
                if receipt[0] != fingerprint:
                    return mismatch()
                if receipt[2] is None:
                    return {"state": "in_flight"}
                return {"state": "saved", "receipt": json.loads(receipt[2])}
            if ordinal != progress["completed"] or progress["phase"] != "ready":
                raise ValueError("INVALID_HOP_CURSOR")
            token = str(uuid4())
            conn.execute(
                "INSERT INTO routine_hop_receipts VALUES(?,?,?,?,NULL)", (run_id, ordinal, fingerprint, token)
            )
            progress["phase"] = "executing"
            save("running")
            return {"state": "claimed", "token": token}
        if action != "finish_hop" or receipt is None or fields.get("token") != receipt[1]:
            raise ValueError("UNKNOWN_HOP_CLAIM")
        record = fields.get("receipt")
        if (
            not isinstance(record, dict)
            or ("value" in record) == ("error" in record)
            or not isinstance(record.get("routes"), list)
            or not isinstance(record.get("protected"), bool)
        ):
            raise ValueError("INVALID_HOP_RECEIPT")
        encoded = json.dumps(record, sort_keys=True)
        if receipt[2] is not None:
            if encoded != receipt[2]:
                raise ValueError("CONFLICTING_HOP_RECEIPT")
            return {"state": status}
        conn.execute(
            "UPDATE routine_hop_receipts SET receipt=? WHERE run_id=? AND ordinal=?",
            (encoded, run_id, ordinal),
        )
        progress.update(completed=ordinal + 1, phase="ready")
        save(status)
        return {"state": status}
