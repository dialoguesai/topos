"""Durable boundaries for explicitly independent local inference steps."""
import hashlib
import json
from datetime import datetime, timezone
from uuid import uuid4

from ..storage.db.write_gate import batched_writes


def plan_signature(routine):
    steps = routine.get("shared_worker_steps")
    if steps is None:
        return None
    targets = routine.get("targets") or []
    output = routine.get("output_config") or {}
    model = routine.get("llm_config") or {}
    if not (isinstance(steps, list) and 1 <= len(steps) <= min(32, routine.get("max_agent_steps", 8))
            and all(isinstance(step, str) and step.strip() and len(step) <= 16384 for step in steps)
            and len(targets) == 1 and targets[0].get("deployment_profile") == "local"
            and targets[0].get("query_path") in (None, "owner")
            and model.get("provider") == "ollama" and model.get("model")
            and not (set(model) - {"model", "provider"})
            and output.get("destination") == "run_history" and not output.get("recipients")
            and not output.get("notify_on_completion") and not output.get("notify_on_failure")
            and not routine.get("save_to_topos")):
        raise ValueError("INVALID_SHARED_WORKER_PLAN")
    definition = [routine["prompt"], steps, targets, model, output]
    return hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()


def advance(conn, *, engine_id, run_id, action, token=None, output=None):
    """Reserve one step, or acknowledge its exact claim. No DB lock spans model I/O."""
    if action not in ("claim", "finish", "fail"):
        raise ValueError("INVALID_STEP_ACTION")
    if action == "finish" and not (isinstance(output, str) and output.strip() and len(output) <= 65536):
        raise ValueError("INVALID_STEP_OUTPUT")
    with batched_writes(conn):
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""
            SELECT r.status, r.payload_json AS run, d.payload_json AS routine, d.deleted_at
            FROM routine_runs r JOIN routines d ON d.id=r.routine_id
            WHERE r.id=? AND r.engine_id=? AND d.engine_id=r.engine_id AND d.owner_user_id=r.owner_user_id
        """, (run_id, engine_id)).fetchone()
        if row is None:
            raise ValueError("RUN_NOT_FOUND")
        run = json.loads(row["run"])
        progress = run.get("shared_worker")
        if not progress:
            raise ValueError("RUN_HAS_NO_STEP_PLAN")
        status = row["status"]
        now = datetime.now(timezone.utc).isoformat()
        index = progress["completed"]
        def save(state):
            run.update(status=state, updated_at=now)
            if state in ("completed", "failed", "cancelled") and not run.get("completed_at"):
                run["completed_at"] = now
            conn.execute("UPDATE routine_runs SET status=?, payload_json=?, updated_at=? WHERE id=?",
                         (state, json.dumps(run), now, run_id))

        if action == "claim":
            if status not in ("queued", "running"):
                return {"state": status}
            if progress["phase"] == "executing":
                return {"state": "in_flight"}
            routine = json.loads(row["routine"])
            signature = plan_signature(routine)
            if row["deleted_at"] or signature != progress["signature"]:
                run["error"] = "Routine definition changed before the next step"
                save("failed")
                return {"state": "failed"}
            claim = str(uuid4())
            conn.execute("INSERT INTO routine_step_results(run_id, ordinal, claim) VALUES(?,?,?)",
                         (run_id, index, claim))
            progress["phase"] = "executing"
            run["started_at"] = run.get("started_at") or now
            save("running")
            return {"state": "claimed", "ordinal": index, "token": claim,
                    "prompt": routine["prompt"] + "\n" + routine["shared_worker_steps"][index],
                    "model": routine["llm_config"]["model"]}

        step = conn.execute("SELECT ordinal, output FROM routine_step_results WHERE run_id=? AND claim=?",
                            (run_id, token)).fetchone()
        if step is None:
            raise ValueError("UNKNOWN_STEP_CLAIM")
        if step["output"] is not None:
            if action != "finish" or output != step["output"]:
                raise ValueError("STEP_RECEIPT_CONFLICT")
            return {"state": status}
        if index != step["ordinal"] or progress["phase"] != "executing":
            raise ValueError("STEP_RECEIPT_CONFLICT")
        if action == "fail":
            if status == "running":
                run["error"] = "Shared worker step failed before returning usable output"
                progress["phase"] = "failed"
                save("failed")
                status = "failed"
            return {"state": status}
        conn.execute("UPDATE routine_step_results SET output=? WHERE run_id=? AND claim=?",
                     (output, run_id, token))
        progress["completed"] += 1
        progress["phase"] = "ready"
        if status == "running" and progress["completed"] == progress["total"]:
            outputs = conn.execute("SELECT output FROM routine_step_results WHERE run_id=? ORDER BY ordinal", (run_id,))
            run["result"] = {"summary": "\n".join(r[0] for r in outputs), "finish_reason": "final"}
            progress["phase"] = "done"
            status = "completed"
        save(status)
        return {"state": status}
