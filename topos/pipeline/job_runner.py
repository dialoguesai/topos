"""Background worker for durable pipeline jobs."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import socket
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

from ..storage.db.write_gate import is_busy_error
from . import job_secrets
# Safe at import time: derivation_recovery has no module-level heavy imports.
from ..enrichment.derivation_recovery import SIGNAL_DERIVE_RETRY_KIND
# Safe at import time too: stdlib only at module level.
from ..ingestion.embeddings_catchup import CATCHUP_KINDS as EMBEDDINGS_CATCHUP_KINDS
from ..ingestion.embeddings_catchup import CONTINUING_KINDS as EMBEDDINGS_CATCHUP_CONTINUING_KINDS
from ..ingestion.stale_text_catchup import CONTINUING_KINDS as STALE_TEXT_CONTINUING_KINDS
from ..ingestion.stale_text_catchup import KIND as STALE_TEXT_KIND
# Stdlib only at module level as well.
from ..ingestion.truth_inbound import KIND as TRUTH_INBOUND_KIND
from .job_store import (
    DEFAULT_LEASE_SECONDS,
    claim_matching_queued_jobs,
    claim_next_job,
    close_retired_jobs,
    complete_job,
    enqueue_job,
    fail_job,
    recover_stale_jobs,
    record_derivation_completion,
    renew_job_lease,
    requeue_job,
    update_job_progress,
    withhold_persisted_secrets,
)

logger = logging.getLogger("topos.pipeline.job_runner")

_worker_task: Optional[asyncio.Task] = None
#: Worker for _LONG_RUNNING_KINDS. Separate task, same lock and lifecycle.
_long_worker_task: Optional[asyncio.Task] = None
#: Worker for _CATCHUP_KINDS. Separate task, same lock and lifecycle.
_catchup_worker_task: Optional[asyncio.Task] = None
_worker_lock = threading.Lock()
_lease_owner = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"

ExecutorFn = Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]


def _enabled() -> bool:
    return os.environ.get("TOPOS_PIPELINE_WORKER", "on").strip().lower() not in (
        "0",
        "false",
        "off",
        "no",
    )


async def _execute_inbox_deferred_enrichment(payload: Dict[str, Any]) -> Dict[str, Any]:
    from ..ingestion.ingest_helpers import run_inbox_deferred_enrichment

    return await run_inbox_deferred_enrichment(payload)


async def _execute_file_ingestion(payload: Dict[str, Any]) -> Dict[str, Any]:
    import base64

    from ..ingestion.ingest_helpers import ingest_file_payload

    progress_api_url = payload.get("progress_api_url")
    progress_api_key = payload.get("progress_api_key")
    job_id = payload.get("job_id")
    dataset_id = str(payload.get("dataset_id") or "")
    owner_user_id = payload.get("owner_user_id")

    ingest_options = payload.get("ingest_options")
    ingest_options = ingest_options if isinstance(ingest_options, dict) else None
    # Recorded by the door that queued the job (start_ingestion). Never the
    # ambient principal: this worker task inherited the context of whichever
    # request started it. A job queued before writer classes existed has none.
    from ..features.provenance.writer_class import WRITER_UNRECORDED

    writer_class = str(payload.get("writer_class") or WRITER_UNRECORDED)

    file_bytes = payload.get("file_bytes")
    if not file_bytes and payload.get("file_base64"):
        file_bytes = base64.b64decode(str(payload["file_base64"]))
    if not file_bytes and payload.get("file_url"):
        from ..core.handlers.ingest import _download_ingestion_payload

        file_bytes = await _download_ingestion_payload(str(payload["file_url"]))

    if file_bytes is not None:
        result = await ingest_file_payload(
            dataset_id=dataset_id,
            schema_id=str(payload.get("schema_id") or ""),
            file_bytes=file_bytes,
            file_format=str(payload.get("file_format") or "jsonl"),
            job_id=job_id,
            source_id=payload.get("source_id"),
            source_definition=payload.get("source_definition"),
            progress_api_url=progress_api_url,
            progress_api_key=progress_api_key,
            ingest_options=ingest_options,
            writer_class=writer_class,
        )
    else:
        result = await ingest_file_payload(
            dataset_id=dataset_id,
            schema_id=str(payload.get("schema_id") or ""),
            file_path=payload.get("file_path"),
            file_format=str(payload.get("file_format") or "jsonl"),
            job_id=job_id,
            source_id=payload.get("source_id"),
            source_definition=payload.get("source_definition"),
            progress_api_url=progress_api_url,
            progress_api_key=progress_api_key,
            ingest_options=ingest_options,
            writer_class=writer_class,
        )

    if progress_api_url and progress_api_key:
        try:
            import httpx

            status = "completed" if str(result.get("status") or "ok") == "ok" else "failed"
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(
                    f"{progress_api_url}/v1/ingestion/progress",
                    json={
                        "job_id": job_id,
                        "user_id": owner_user_id,
                        "dataset_id": dataset_id,
                        "status": status,
                        "progress_percent": 100.0 if status == "completed" else 0.0,
                        "records_processed": result.get("records_processed", 0),
                        "records_total": result.get("records_total"),
                        "error_message": result.get("error"),
                    },
                    headers={"Authorization": f"Bearer {progress_api_key}"},
                )
        except Exception as exc:
            logger.debug("file ingestion progress post failed: %s", exc)
    return result


async def _execute_enrichment_process_source(payload: Dict[str, Any]) -> Dict[str, Any]:
    from ..api.enrichment import _process_enrichment_core

    return await _process_enrichment_core(
        source_id=str(payload.get("source_id") or ""),
        dataset_id=payload.get("dataset_id"),
        job_names=payload.get("job_names"),
        force_reprocess=bool(payload.get("force_reprocess")),
        include_signal=True,
        progress_updater=payload.get("_progress_updater"),
    )


async def _execute_topic_consolidation(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Full topic-cluster recompute, deferred out of the ingest path.

    Queued by ``topic_clusters_job`` when consolidation comes due. Running it
    inline cost 44s inside an 88-record batch while holding the write gate; here
    it runs alone, and only after the batch that triggered it has finished.
    """
    from ..core.state import get_db_connection
    from ..enrichment.pipeline_activity import is_derivation_in_flight, derivation_in_flight
    from ..features.signal.topic_clustering import (
        _resolved_topic_cluster_source_ids,
        recompute_topic_clusters,
    )

    if is_derivation_in_flight():
        # Re-queued rather than run: a consolidation during a batch is exactly
        # what this executor exists to avoid.
        return {"status": "error", "error": "derivation in flight; will retry"}

    def _run() -> Dict[str, Any]:
        # Fetched INSIDE the worker thread: get_db_connection is thread-local,
        # and handing the loop thread's connection across threads is the
        # sharing that caused the 2026-07-30 transaction corruption.
        own = get_db_connection()
        if own is None:
            return {"status": "error", "error": "no database connection"}
        result = recompute_topic_clusters(
            own,
            source_ids=list(_resolved_topic_cluster_source_ids()),
            sync_batch_id=None,
            min_records=3,
        )
        if str(result.get("status") or "") not in ("error", "skipped"):
            from ..features.entities.graph_refresh import mark_graph_dirty
            mark_graph_dirty()
        return result

    with derivation_in_flight():
        result = await asyncio.to_thread(_run)
    if str(result.get("status") or "") == "error":
        return result
    logger.info("topic consolidation complete: %s", result)
    return {"status": "ok", "result": result}


async def _execute_signal_derive_retry(payload: Dict[str, Any]) -> Dict[str, Any]:
    from ..enrichment.derivation_recovery import run_derivation_retry_job

    return await run_derivation_retry_job(payload)


LOCAL_SYNC_KIND = "local_sync"


async def _execute_local_sync(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Run one local sync (iMessage, Signal, an AI coding tool) to completion, off the request path.

    This is the whole reason the kind exists. ``run_imessage_sync`` drains the
    entire backlog — hours on a first run — and it used to be awaited inside the
    websocket handler, so the control plane hit its 20s engine deadline and
    answered 504 while the sync kept going invisibly. The work always survived;
    the *receipt* never landed, because the coroutine that would have written it
    was gone. Here the executor owns the receipt, so it is written whether or not
    anyone is still listening.

    The body is a plain blocking ``def``, and this coroutine is awaited on the
    event-loop thread (``process_job``), so every part of it runs in
    ``asyncio.to_thread`` with the connection fetched INSIDE the thread — a
    connection handed across threads is the 2026-07-30 transaction corruption.
    """
    source_id = str(payload.get("source_id") or "").strip()
    dataset_id = str(payload.get("dataset_id") or "").strip()
    sync_options = payload.get("sync_options")
    progress_updater = payload.get("_progress_updater")
    job_id = str(payload.get("_job_id") or "")
    # A caller-supplied Signal key lives only in the enqueuing process's memory
    # (job_secrets). After a restart the row still names it as withheld but no
    # value came back; the sync may still work from Signal's own key, and if it
    # does not, the error must say what was lost.
    signal_key_lost = (
        source_id == "signal"
        and "sync_options.signal_hex_key" in (payload.get(job_secrets.WITHHELD_FIELD) or [])
        and not (isinstance(sync_options, dict) and sync_options.get("signal_hex_key"))
    )

    def _on_batch(progress: Dict[str, Any]) -> None:
        """Report a batch and prove the job is still alive, in that order.

        The lease is renewed here rather than on a timer because a batch is the
        only moment this job is provably making progress; a heartbeat that ran
        independently of the work would keep claiming liveness for a sync that
        had silently stopped.
        """
        if progress_updater is not None:
            progress_updater(progress)
        if not job_id:
            return
        try:
            from ..core.state import get_db_connection

            own = get_db_connection()
            if own is not None:
                renew_job_lease(own, job_id, lease_seconds=LONG_JOB_LEASE_SECONDS)
        except Exception as exc:  # noqa: BLE001 — liveness is best-effort
            logger.debug("lease renewal failed job_id=%s: %s", job_id, exc)

    if not source_id or not dataset_id:
        return {"status": "error", "error": "source_id and dataset_id required"}
    # The one table every door reads (CONTRACTS.md §2.8): a source that is not in it cannot run here.
    from ..ingestion.local_sync_jobs import no_receipt_codes, runner_for

    runner = runner_for(source_id)
    if runner is None:
        return {"status": "error", "error": f"sync not implemented for source_id={source_id}"}

    def _run() -> Dict[str, Any]:
        from ..core.state import get_db_connection
        from ..ingestion.local_sync import (
            OUTCOME_NEEDS_CONFIRMATION,
            OUTCOME_PREVIEW,
            sync_batch_size,
        )
        from ..storage.source_settings import update_sync_result

        own = get_db_connection()
        if own is None:
            return {"status": "error", "error": "no database connection"}

        batch_size = sync_batch_size(sync_options if isinstance(sync_options, dict) else None)
        result = runner.run(
            dataset_id, sync_options=sync_options, progress_cb=_on_batch, batch_size=batch_size
        )

        status = str(result.get("status") or "error")
        if status != "ok" and signal_key_lost:
            result = {
                **result,
                "error": (
                    f"{result.get('error') or 'Sync failed'} — the Signal key supplied with "
                    "this sync is not kept once the node restarts; start the sync again "
                    "with the key."
                ),
            }
        outcome = str(result.get("outcome") or "")
        code = str(result.get("code") or "")
        # No receipt when nothing was synced and nothing failed on its own
        # account: a plan waiting for the owner, or a preview, must not move
        # last_sync_at; a run refused because another holds the dataset leaves
        # the receipt to that run; and a dataset refused as not enrolled (or a
        # source that is not enabled, paused, or unpaired) must not get a source
        # row, whose INSERT alone moves the enrollment's clock and defaults to
        # enabled=1. The code set lives beside the runner table.
        write_receipt = outcome not in (OUTCOME_NEEDS_CONFIRMATION, OUTCOME_PREVIEW) and code not in no_receipt_codes()
        # The receipt, on this thread, where taking the write gate is legal.
        # Both branches are best-effort: a sync that moved rows must not be
        # reported as failed because its bookkeeping write lost a lock race.
        try:
            if not write_receipt:
                pass
            elif status == "ok":
                update_sync_result(
                    own, dataset_id, source_id,
                    success=True,
                    last_sync_at=datetime.now(timezone.utc).isoformat(),
                )
            else:
                update_sync_result(
                    own, dataset_id, source_id,
                    success=False,
                    last_error=str(result.get("error") or "Sync failed"),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("sync receipt write failed source=%s: %s", source_id, exc)

        # The runner's own follow-up, from the table: iMessage attaches its `sync` summary and,
        # like Signal, refreshes messenger analytics after a run that moved rows (the node's own
        # HTTP route always did and the websocket handler never did, so the same sync produced
        # different state depending on which door it came through; the executor is the single
        # door). The AI-tool runners attach their summary with the reader's ledger. An up-to-date
        # run recounts nothing, and a failure here never loses a landed sync.
        if runner.post_sync is not None:
            try:
                decorated = runner.post_sync(own, dataset_id, result, sync_options)
                if isinstance(decorated, dict):
                    result = decorated
            except Exception as exc:  # noqa: BLE001 — never fail a good sync on its follow-up
                logger.warning("post-sync follow-up failed source=%s: %s", source_id, exc)

        # _mark_done reads `messages_processed`; the sync functions speak
        # `records_processed`. Alias rather than rename, so the direct callers
        # and the tests that pin the sync's own return shape stay valid.
        if "records_processed" in result and "messages_processed" not in result:
            result = {**result, "messages_processed": result.get("records_processed", 0)}
        return result

    return await asyncio.to_thread(_run)


def _sync_summary(result: Dict[str, Any], sync_options: Any) -> Dict[str, Any]:
    """What a finished iMessage sync reports to whoever polls its job: counts and the plan.

    Carried into the job's progress by ``_mark_done`` as ``sync``, so the app can
    tell "imported", "up to date" and "waiting for you to confirm" apart. Never a
    message body.
    """
    options = sync_options if isinstance(sync_options, dict) else {}
    summary = {
        key: result.get(key)
        for key in (
            "outcome",
            "plan",
            "records_processed",
            "records_skipped",
            "records_held",
            "start_rowid",
            "high_water_rowid",
            "last_record_id",
            "code",
            "error",
        )
        if result.get(key) is not None
    }
    summary["trigger"] = str(options.get("trigger") or "manual")
    return summary


async def _execute_ai_tool_catchup(payload: Dict[str, Any]) -> Dict[str, Any]:
    from ..ingestion.ai_tool_catchup import execute_catchup

    return await execute_catchup(payload)


def _enqueue_ai_tool_catchup(conn: Any, source_id: Optional[str] = None, retry_failed: bool = False) -> None:
    from ..ingestion.ai_tool_catchup import enqueue_catchup

    try:
        enqueue_catchup(conn, source_id, retry_failed)
    except Exception:
        logger.warning("Coding-session catch-up discovery failed", exc_info=True)


async def _execute_embeddings_catchup(payload: Dict[str, Any]) -> Dict[str, Any]:
    from ..ingestion.embeddings_catchup import execute_catchup

    return await execute_catchup(payload)


async def _execute_stale_text_catchup(payload: Dict[str, Any]) -> Dict[str, Any]:
    from ..ingestion.stale_text_catchup import execute_catchup

    return await execute_catchup(payload)


def _enqueue_embeddings_catchup(conn: Any, source_id: Optional[str] = None) -> None:
    """Discovery for every embeddings catch-up: the owner-started lanes and the stale-text pass."""
    from ..ingestion import stale_text_catchup
    from ..ingestion.embeddings_catchup import enqueue_catchup

    try:
        enqueue_catchup(conn, source_id)
    except Exception:
        logger.warning("Embeddings catch-up discovery failed", exc_info=True)
    try:
        stale_text_catchup.enqueue_catchup(conn, source_id)
    except Exception:
        logger.warning("Stale-text embeddings discovery failed", exc_info=True)


async def _execute_truth_inbound(payload: Dict[str, Any]) -> Dict[str, Any]:
    from ..ingestion.truth_inbound import execute_truth_check

    return await execute_truth_check(payload)


def _enqueue_truth_inbound(conn: Any) -> None:
    """The owner's inbound truth lane: queue its next batch when it is on and has nothing in flight."""
    from ..ingestion.truth_inbound import enqueue_truth_checks

    try:
        enqueue_truth_checks(conn)
    except Exception:
        logger.warning("Truth lane discovery failed", exc_info=True)


EXECUTORS: Dict[str, ExecutorFn] = {
    "ai_tool_enrichment_catchup": _execute_ai_tool_catchup,
    **{kind: _execute_embeddings_catchup for kind in EMBEDDINGS_CATCHUP_KINDS},
    STALE_TEXT_KIND: _execute_stale_text_catchup,
    TRUTH_INBOUND_KIND: _execute_truth_inbound,
    "inbox_deferred_enrichment": _execute_inbox_deferred_enrichment,
    "file_ingestion": _execute_file_ingestion,
    "enrichment_process_source": _execute_enrichment_process_source,
    "topic_consolidation": _execute_topic_consolidation,
    SIGNAL_DERIVE_RETRY_KIND: _execute_signal_derive_retry,
    LOCAL_SYNC_KIND: _execute_local_sync,
}

#: Kinds this node no longer runs, with the reason written on any leftover row. An installed node can still hold a
#: queued (or leased) row of one from before the upgrade; with no executor it would sit 'queued' for good (the
#: claims only take kinds in EXECUTORS), so startup closes it as 'done' with this reason instead
#: (``recover_pipeline_jobs``). Never re-add a kind here to EXECUTORS.
RETIRED_KINDS: Dict[str, str] = {
    # The 1.5.23 reflection sweep (owner decision G6), removed in 1.5.39: an app reads ``pack_facts`` and finds,
    # composes and labels conversations itself, so the node no longer builds reflection candidates.
    "reflection_sweep": "retired in 1.5.39: apps read pack_facts and compose themselves (G6)",
}

#: The kinds that bring records in: an import, an inbox delivery, a source's sync. Every other kind works on what is
#: already stored. The heartbeat's ``backlog`` (``engine/registration.py``) reports the two groups apart, as
#: ``ingestion`` and ``jobs``, from the counts ``sharing_readiness`` already holds.
INGESTION_KINDS: frozenset[str] = frozenset({"file_ingestion", "inbox_deferred_enrichment", LOCAL_SYNC_KIND})


#: Kinds that run for minutes-to-hours and therefore get their own worker.
#: The general loop is strictly serial — one claim, then ``await process_job``
#: inline — so a multi-hour iMessage sync sitting in it would stall
#: inbox_deferred_enrichment, file_ingestion, enrichment_process_source,
#: topic_consolidation and signal_derive_retry for its whole run. Partitioning
#: by kind keeps that queue moving at exactly its present speed; the long lane
#: is separately serial, which is also the guard that stops two syncs of the
#: same source overlapping on one SQLite file.
_LONG_RUNNING_KINDS: frozenset[str] = frozenset({LOCAL_SYNC_KIND})

#: Lease for the long lane. The default 300s is shorter than a SINGLE iMessage
#: batch (~9 min here), so a healthy sync would spend most of its life looking
#: dead to anything that reads the table — including the queued/running check
#: that stops two syncs running at once. Long enough to cover a batch, short
#: enough that a real death is noticed in minutes; the executor also renews it
#: on every batch, so this is the worst case after a crash, not the norm.
LONG_JOB_LEASE_SECONDS = 1800

#: Idle cadence for the long lane. Every tick claims against SQLite under the
#: write gate, and this lane's kinds fire a few times a day — polling them four
#: times a second would double the queue's idle gate traffic to watch for work
#: that is almost never there, on a node whose write-gate contention is what put
#: the sync in a job in the first place. A newly enqueued sync waits at most
#: _LONG_MAX_POLL_SECONDS to start, which is nothing against a run measured in
#: hours, and the caller stamps the row 'processing' before that.
_LONG_IDLE_POLL_SECONDS = 1.0
_LONG_MAX_POLL_SECONDS = 10.0

#: Kinds that embed what was stored before, a bounded batch at a time, and get
#: their own worker: every lane of ``embeddings_catchup`` (local sync, imported AI
#: chat). A batch is local CPU work (MiniLM) of seconds, and nothing in the
#: general lane is a reason for it to wait: on one node on 22 Oct 2026 the first
#: approved local-sync batch sat queued over three hours behind ~26
#: coding-session derive jobs (the local model, minutes each), and each finished
#: batch queued the next at the back of that oldest-first queue, behind whatever
#: the hourly syncs had added meanwhile. Nor in the long lane, where it would wait
#: out every sync, and a first iMessage sync runs for hours. Its own lane also
#: means a batch slowed by a cold model load never holds up the general queue.
#: One source's batches still run one at a time, after its own ingest
#: (``embeddings_catchup.enqueue_catchup`` queues the next only when none is in
#: flight), and each batch takes the write gate only for its vectors and markers,
#: as before. The stale-text pass (``stale_text_catchup``) runs here too: a page is reads
#: and hashing plus the model for the rows whose text changed, and it must not wait behind
#: derive jobs or syncs any more than the other two.
#:
#: The owner's inbound truth lane (``truth_inbound``) runs here too: a background check of rows already stored, a
#: bounded batch at a time (about a minute), paced by the owner's rate, and never on the request path.
_CATCHUP_KINDS: frozenset[str] = frozenset((*EMBEDDINGS_CATCHUP_KINDS, STALE_TEXT_KIND, TRUTH_INBOUND_KIND))


def _note_queued(conn, label: str, kinds: list[str]) -> None:
    """OFF2N: what this lane has queued now, by kind, for readiness's backlog (``sharing_readiness``). One read on the
    claim's own thread, after its claim; never raises."""
    if not kinds:
        return
    try:
        from ..permissions_v2 import sharing_readiness

        marks = ",".join("?" for _ in kinds)
        rows = conn.execute(
            f"SELECT kind, COUNT(*) FROM pipeline_jobs WHERE status='queued' AND kind IN ({marks}) GROUP BY kind",
            list(kinds),
        ).fetchall()
        sharing_readiness.note_queued(label, {str(row[0]): int(row[1]) for row in rows})
    except Exception as exc:  # noqa: BLE001 -- a count is never a reason for the claim loop to fail
        logger.debug("%s queued count skipped: %s", label, type(exc).__name__)


def _executable_kinds() -> list[str]:
    """Kinds the general worker may claim. Computed per claim so tests that patch
    EXECUTORS are honored. A queued row of any other kind (e.g. written by a
    newer node version) stays queued and visible instead of being claimed and
    immediately failed as unknown."""
    return sorted(set(EXECUTORS) - _LONG_RUNNING_KINDS - _CATCHUP_KINDS)


def _claimable_kinds(conn, kinds: list[str]) -> list[str]:
    """Coalesce global topic work behind the bounded coding recovery queue.

    Incremental assignment still runs in every batch. Rebuilding all clusters
    whenever its candidate pool reaches 100 would repeatedly relabel the whole
    corpus while thousands of coding records still await vectors. A newly
    collected coding batch also holds consolidation: recovery discovery waits
    for that ordinary batch to finish before queuing its next chunk.
    """
    if "topic_consolidation" not in kinds or "ai_tool_enrichment_catchup" not in kinds:
        return kinds
    from ..ingestion.ai_tool_sync import AI_TOOL_SOURCE_IDS
    marks = ",".join("?" for _ in AI_TOOL_SOURCE_IDS)
    pending = conn.execute(
        "SELECT 1 FROM pipeline_jobs WHERE status IN ('queued','running') AND "
        "(kind='ai_tool_enrichment_catchup' OR "
        f"(kind='inbox_deferred_enrichment' AND source_id IN ({marks}))) LIMIT 1",
        list(AI_TOOL_SOURCE_IDS),
    ).fetchone()
    return [kind for kind in kinds if kind != "topic_consolidation"] if pending else kinds


def _long_running_kinds() -> list[str]:
    """Kinds the dedicated long-job worker may claim.

    Intersected with EXECUTORS for the same reason ``_executable_kinds`` is
    computed per claim: a test that patches EXECUTORS must not leave this loop
    claiming rows nothing can run.
    """
    return sorted(set(EXECUTORS) & _LONG_RUNNING_KINDS)


def _catchup_kinds() -> list[str]:
    """Kinds the catch-up worker may claim, intersected with EXECUTORS like the long lane's."""
    return sorted(set(EXECUTORS) & _CATCHUP_KINDS)


#: Upper bound on inbox jobs merged into one derive batch. A CP backlog after
#: downtime arrives as one job per delivery (usually one record each); merging
#: them runs the per-batch jobs (dimension briefs, topic work) once instead of
#: once per delivery. Leftovers beyond the cap stay queued for the next cycle.
_COALESCE_MAX_JOBS = 100
#: Records one coalesced derive batch may carry. Matches the coding-session
#: recovery batch (``ai_tool_catchup.BATCH_SIZE``) and stays inside incremental
#: topic assignment's 200-record limit. A batch commits its progress markers only
#: when it ends, so this is also the most work a node restart can throw away.
_COALESCE_MAX_RECORDS = 128


def _coalesce_inbox_jobs(
    conn, job: Dict[str, Any], payload: Dict[str, Any]
) -> tuple[list[Dict[str, Any]], Dict[str, Any]]:
    """Merge queued inbox jobs for the same source into this job's batch."""
    own_records = len(payload.get("canonical_records") or [])
    if own_records >= _COALESCE_MAX_RECORDS:
        return [job], payload
    siblings = claim_matching_queued_jobs(
        conn,
        lease_owner=_lease_owner,
        kind=str(job["kind"]),
        source_id=job.get("source_id"),
        limit=_COALESCE_MAX_JOBS,
        max_records=_COALESCE_MAX_RECORDS,
        records_already=own_records,
    )
    if not siblings:
        return [job], payload
    merged_records = list(payload.get("canonical_records") or [])
    for sibling in siblings:
        merged_records.extend((sibling.get("payload") or {}).get("canonical_records") or [])
    merged_payload = {**payload, "canonical_records": merged_records}
    logger.info(
        "coalesced %d inbox jobs into one derive batch: source=%s records=%d",
        len(siblings) + 1,
        job.get("source_id"),
        len(merged_records),
    )
    return [job, *siblings], merged_payload


def _split_oversized_inbox_job(conn, job: Dict[str, Any], payload: Dict[str, Any]) -> List[str]:
    """Queue a coding-session job's records as cap-sized jobs and close the original.

    1.5.10–1.5.13 queued one deferred-enrichment job per transcript batch of up
    to 2,000 records. Such a job runs as one executor call that commits nothing
    until it ends, so a restart loses all of it. Splitting before any model work
    lets an upgraded node resume those queues in bounded, restartable pieces.
    Children are keyed on the parent, so a second claim of the same parent (a
    stop between the split and the parent's completion) queues nothing new.
    Returns the child job ids in record order.
    """
    records = list(payload.get("canonical_records") or [])
    parent_id = str(job["job_id"])
    parent_key = str(job.get("idempotency_key") or parent_id)
    children: List[str] = []
    for part, start in enumerate(range(0, len(records), _COALESCE_MAX_RECORDS)):
        chunk = records[start:start + _COALESCE_MAX_RECORDS]
        children.append(enqueue_job(
            conn,
            kind=str(job["kind"]),
            source_id=job.get("source_id"),
            sync_batch_id=job.get("sync_batch_id"),
            idempotency_key=f"{parent_key}:part{part}",
            payload={**payload, "canonical_records": chunk},
        ))
    complete_job(conn, parent_id, detail={"status": "split", "split_into": children,
                                          "records": len(records)})
    logger.info("split an oversized derive job into %d jobs of at most %d records: source=%s records=%d",
                len(children), _COALESCE_MAX_RECORDS, job.get("source_id"), len(records))
    return children


def _splits_before_running(kind: str, job: Dict[str, Any], payload: Dict[str, Any]) -> bool:
    """Only coding-session deferred jobs over the cap, and never one carrying a write receipt."""
    if kind != "inbox_deferred_enrichment" or job.get("write_id"):
        return False
    if len(payload.get("canonical_records") or []) <= _COALESCE_MAX_RECORDS:
        return False
    from ..ingestion.ai_tool_sync import AI_TOOL_SOURCE_IDS

    return str(job.get("source_id") or "") in AI_TOOL_SOURCE_IDS


async def _run_db(conn_factory: Callable[[], Any], fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run one job-store write on a worker thread with that thread's own connection.

    Every job-store helper takes the process-wide write gate — a blocking OS
    lock. Run on the event loop, that stalls every coroutine behind whatever
    writer currently holds it (on 2026-08-07: a graph rebuild holding it 156s,
    with the control-plane keepalive in the blast radius). The factory is
    invoked INSIDE the thread so the loop thread's connection never crosses
    threads — handing it across is the sharing that caused the 2026-07-30
    transaction corruption.
    """

    def _call() -> Any:
        own = conn_factory()
        if own is None:
            raise RuntimeError("no database connection for pipeline job store")
        return fn(own, *args, **kwargs)

    return await asyncio.to_thread(_call)


async def report_terminal_failure(
    payload: Dict[str, Any], job_ids: List[str], error: str
) -> None:
    """Tell the control plane a job died. Best-effort, never raises.

    Without this a crash is written only to the node's own database, so the last
    thing the control plane ever hears is the ``processing / 0%`` the run posts
    before it starts. The job then reads as *working* forever — a failed import
    and a slow one look identical, which is the worst state a progress display
    can be in, because there is nothing the user can do to tell them apart.

    Uses the same channel and credentials the progress updates already use, so
    a job that could report progress can always report its own death.
    """
    url = str(payload.get("progress_api_url") or "").strip()
    key = str(payload.get("progress_api_key") or "").strip()
    if not url or not key or not job_ids:
        return
    try:
        import httpx

        async with httpx.AsyncClient(timeout=10.0) as client:
            for job_id in job_ids:
                await client.post(
                    f"{url.rstrip('/')}/v1/ingestion/progress",
                    json={
                        "job_id": str(job_id),
                        "dataset_id": str(payload.get("dataset_id") or ""),
                        "status": "failed",
                        "current_step": "failed",
                        "error_message": error[:2000],
                    },
                    headers={"Authorization": f"Bearer {key}"},
                )
    except Exception as exc:  # noqa: BLE001 — reporting must never mask the failure
        logger.warning("could not report job failure upstream job_ids=%s: %s", job_ids, exc)


async def _requeue_stopped_jobs(
    conn_factory: Callable[[], Any], jobs: List[Dict[str, Any]], why: object
) -> None:
    def _requeue(own: Any) -> None:
        for entry in jobs:
            requeue_job(own, str(entry["job_id"]))

    await _run_db(conn_factory, _requeue)
    logger.info(
        "pipeline job(s) %s requeued: %s",
        ", ".join(str(e["job_id"]) for e in jobs),
        why,
    )


async def process_job(conn_factory: Callable[[], Any], job: Dict[str, Any]) -> None:
    """Run one claimed job (plus any coalesced siblings) to completion."""
    job_id = str(job["job_id"])
    kind = str(job["kind"])

    executor = EXECUTORS.get(kind)
    if executor is None:
        await _run_db(conn_factory, fail_job, job_id, error=f"Unknown job kind: {kind}")
        job_secrets.release(job_id)
        return

    def _progress_updater(progress: Dict[str, Any]) -> None:
        def _write() -> None:
            try:
                own = conn_factory()
                if own is not None:
                    update_job_progress(own, job_id, progress)
            except Exception as exc:  # noqa: BLE001 — progress is best-effort
                logger.debug("job progress write failed job_id=%s: %s", job_id, exc)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            _write()
        else:
            # Called from async executor code: never take the write gate on
            # the event-loop thread.
            loop.run_in_executor(None, _write)

    # Credentials were withheld from the row at enqueue; the executor gets them
    # back here, and they are released below once the job cannot run again.
    payload = job_secrets.restore(job_id, dict(job.get("payload") or {}))
    jobs = [job]
    if _splits_before_running(kind, job, payload):
        await _run_db(conn_factory, _split_oversized_inbox_job, job, payload)
        job_secrets.release(job_id)
        return
    if kind == "inbox_deferred_enrichment":
        jobs, payload = await _run_db(conn_factory, _coalesce_inbox_jobs, job, payload)
    if kind in ("enrichment_process_source", "ai_tool_enrichment_catchup", LOCAL_SYNC_KIND, *EMBEDDINGS_CATCHUP_KINDS,
                STALE_TEXT_KIND):
        payload["_progress_updater"] = _progress_updater
    if kind == LOCAL_SYNC_KIND:
        payload["_job_id"] = job_id

    from ..features.entities.rebuild_subprocess import GraphRebuildStopped
    from ..features.entities.rebuild_subprocess import accepting as rebuild_children_accepted
    from ..runtime_shutdown import ShutdownInterrupt

    try:
        # NR166 R4a: a pipeline job is background work; its local model calls wait for a share's answer job.
        from ..permissions_v2 import answer_gate

        from ..permissions_v2 import sharing_readiness

        # OFF2N: a catch-up job running is the node catching up (readiness); counted however it ends.
        with answer_gate.background_work(), sharing_readiness.job_running(kind):
            result = await executor(payload)
    except asyncio.CancelledError:
        if pipeline_parked() or not rebuild_children_accepted():
            # The node is stopping, and shutdown_event cancelled this worker
            # before the job saw the stop itself (it cancels right after
            # reaping the rebuild child). Same hand-back as below, or the job
            # sits 'running' until its lease runs out. Outside a stop, a
            # cancelled job is left as it always was.
            try:
                # Bounded: the write gate has no timeout, and every later
                # shutdown step waits behind this one. On a timeout the write
                # still lands from its thread before the process exits.
                await asyncio.wait_for(
                    _requeue_stopped_jobs(conn_factory, jobs, "worker cancelled by node shutdown"),
                    timeout=2.0,
                )
            except Exception as exc:  # noqa: BLE001 — best-effort on the way out
                logger.debug("requeue on shutdown cancel failed job_id=%s: %s", job_id, exc)
        raise
    except ShutdownInterrupt as stop:
        # The node is stopping under this job (its graph fill was stopped).
        # Not a failure -- fail_job would end the import for good -- and not
        # an attempt: hand the claim back, as for a "requeue" result, so the
        # next start picks it up at once rather than when the lease runs out.
        # Re-raised, it ends this worker (_worker_loop returns on it), and a
        # restarted one stays idle until the next startup, so the job is not
        # claimed straight back.
        await _requeue_stopped_jobs(conn_factory, jobs, stop)
        raise
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, GraphRebuildStopped):
            # An executor that waited on a rebuild itself: the same stop.
            await _requeue_stopped_jobs(conn_factory, jobs, exc)
            raise ShutdownInterrupt(str(exc)) from exc
        logger.warning("pipeline job failed job_id=%s kind=%s: %s", job_id, kind, exc, exc_info=exc)

        def _mark_crashed(own: Any, error: str = str(exc)) -> None:
            for entry in jobs:
                fail_job(own, str(entry["job_id"]), error=error)
                update_job_progress(own, str(entry["job_id"]), {"status": "failed", "error": error})

        await _run_db(conn_factory, _mark_crashed)
        # The local write above is invisible to the person watching. Tell the
        # control plane too, or the job reads as "processing" until someone
        # reads a log file.
        await report_terminal_failure(payload, [str(e["job_id"]) for e in jobs], str(exc))
        _release_secrets(jobs)
        return

    if str(result.get("status") or "ok") == "requeue":
        # The executor declined to run right now (e.g. a derivation batch holds
        # the write gate). Hand the claim back untouched — this is a deferral,
        # not an attempt, so the row must not read as failed and must not burn
        # a retry.
        def _requeue(own: Any) -> None:
            for entry in jobs:
                requeue_job(own, str(entry["job_id"]))

        await _run_db(conn_factory, _requeue)
        return

    if str(result.get("status") or "ok") == "error":
        error = str(result.get("error") or result.get("message") or "failed")

        def _mark_failed(own: Any) -> None:
            for entry in jobs:
                fail_job(own, str(entry["job_id"]), error=error)
                update_job_progress(own, str(entry["job_id"]), {"status": "failed", "result": result})

        await _run_db(conn_factory, _mark_failed)
        _release_secrets(jobs)
        return

    def _mark_done(own: Any) -> None:
        for entry in jobs:
            entry_id = str(entry["job_id"])
            complete_job(own, entry_id, detail=result)
            progress = {
                "status": "completed",
                "messages_processed": result.get("messages_processed", 0),
                "records_created": result.get("records_created", {}),
                "errors": result.get("errors", []),
            }
            if isinstance(result.get("sync"), dict):
                # A local sync's outcome and plan: a completed job can still mean
                # "nothing written, waiting for the owner" (needs_confirmation).
                progress["sync"] = result["sync"]
            update_job_progress(own, entry_id, progress)
            if kind == "inbox_deferred_enrichment" and entry.get("write_id"):
                record_derivation_completion(
                    own,
                    write_id=str(entry["write_id"]),
                    job_id=entry_id,
                    source_id=entry.get("source_id"),
                    sync_batch_id=entry.get("sync_batch_id"),
                )

    await _run_db(conn_factory, _mark_done)
    if kind in ("ai_tool_enrichment_catchup", "inbox_deferred_enrichment", LOCAL_SYNC_KIND):
        for sid in {entry.get("source_id") for entry in jobs if entry.get("source_id")}:
            await _run_db(conn_factory, _enqueue_ai_tool_catchup, sid, kind == LOCAL_SYNC_KIND)
    if kind in EMBEDDINGS_CATCHUP_CONTINUING_KINDS or kind in STALE_TEXT_CONTINUING_KINDS:
        # A finished batch queues the next; a finished sync or import picks up
        # what it left owed. Both only for a source whose catch-up the owner started.
        # A finished stale-text page queues the next page; a finished ingest resumes a pass or starts one that is due.
        for sid in {entry.get("source_id") for entry in jobs if entry.get("source_id")}:
            await _run_db(conn_factory, _enqueue_embeddings_catchup, sid)
    if kind in (TRUTH_INBOUND_KIND, LOCAL_SYNC_KIND):
        # A finished truth batch queues the next; a finished iMessage or Signal sync (which does not pass through
        # run_post_canonical_pipeline) queues what it stored. Both only when the owner has the lane on.
        await _run_db(conn_factory, _enqueue_truth_inbound)
    _release_secrets(jobs)


def _release_secrets(jobs: List[Dict[str, Any]]) -> None:
    """Drop held credentials for jobs that reached done or failed.

    A failed row runs again through a fresh enqueue, which supplies its own, or
    through ``requeue_failed_jobs``, which only derivation debts use; those
    carry no secrets, and anything that did would fall back as after a restart.
    """
    for entry in jobs:
        job_secrets.release(str(entry["job_id"]))


#: Idle poll interval. Every tick claims against SQLite, so this is also how
#: often the worker competes for the write gate.
_IDLE_POLL_SECONDS = 0.25
#: Backoff ceiling once the queue has been empty for a while. An idle node has
#: no reason to hit the database four times a second.
_MAX_POLL_SECONDS = 5.0

#: How often to check whether a provider that was blocking parked derivation
#: debts has come back. Deliberately slow: the check is a cached reachability
#: probe and touches the database ONLY on the not-ready → ready edge, so this
#: is the latency of noticing a newly installed model, not a polling cost.
_DEBT_SWEEP_SECONDS = 300.0


async def _maybe_revive_blocked_debts(conn_factory: Callable[[], Any]) -> None:
    """Give parked derivation debts a fresh attempt when their model arrives.

    ``run_derivation_retry_job`` refuses to re-run a debt whose provider is
    absent, so those rows sit 'failed' and nothing else in the queue moves them
    out. Without this the work resumed only when a human hit
    ``POST /signal/derivation-debt/retry``.
    """
    from ..enrichment.derivation_recovery import revive_capability_blocked_debts

    try:
        await _run_db(conn_factory, revive_capability_blocked_debts)
    except Exception as exc:  # noqa: BLE001 — a sweep must never kill the worker
        logger.debug("pipeline debt sweep skipped: %s", exc)


async def _worker_loop(
    conn_factory: Callable[[], Any],
    *,
    kinds_fn: Callable[[], list[str]] = _executable_kinds,
    sweep_debts: bool = True,
    label: str = "pipeline",
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    idle_seconds: float = _IDLE_POLL_SECONDS,
    max_idle_seconds: float = _MAX_POLL_SECONDS,
) -> None:
    """One serial claim-and-run loop over the kinds ``kinds_fn`` returns.

    Three instances run: the general queue, a lane for the long-running kinds
    (see ``_LONG_RUNNING_KINDS``) and one for the embeddings catch-up (see
    ``_CATCHUP_KINDS``). ``sweep_debts`` belongs to the general loop only —
    running the derivation-debt sweep from more than one would multiply its
    database traffic for no benefit.
    """
    from ..features.entities.rebuild_subprocess import accepting as rebuild_children_accepted
    from ..runtime_shutdown import ShutdownInterrupt

    from .. import start_gate

    # Serve first (topos/start_gate.py): with the start gate on, a lane queues its catch-ups and makes its first
    # claim only once the start has settled. A write delivered meanwhile is stored by its own request, and its job
    # waits here with the rest. At once with the gate off, and for a lane started after the start has settled.
    await start_gate.wait_async("pipeline_workers")
    idle_delay = idle_seconds
    next_debt_sweep = 0.0
    if sweep_debts and _enabled():
        await _run_db(conn_factory, _enqueue_ai_tool_catchup, None, True)
        await _run_db(conn_factory, _enqueue_embeddings_catchup, None)
        await _run_db(conn_factory, _enqueue_truth_inbound)
    while True:
        try:
            if not _enabled():
                await asyncio.sleep(1.0)
                continue
            if pipeline_parked() or not rebuild_children_accepted():
                # The node is stopping: the graph-rebuild spawn gate closes at
                # the first stop and reopens at the next startup. A job claimed
                # now would redo its privacy and enrichment work in an exiting
                # process only to be stopped at its graph fill -- and the job a
                # stop just requeued is the one it would claim.
                await asyncio.sleep(1.0)
                continue

            now = time.monotonic()
            if sweep_debts and now >= next_debt_sweep:
                next_debt_sweep = now + _DEBT_SWEEP_SECONDS
                await _maybe_revive_blocked_debts(conn_factory)
                # Rows from a door that queues nothing itself, and a truth lane whose pause has run out.
                try:
                    await _run_db(conn_factory, _enqueue_truth_inbound)
                except Exception as exc:  # noqa: BLE001 — a sweep must never kill the worker
                    logger.debug("truth lane sweep skipped: %s", exc)

            # claim_next_job takes the process-wide write gate — a BLOCKING
            # threading lock. Called directly it ran on the event loop, so every
            # 250ms the loop could stall behind whatever writer held the gate (a
            # batch write, or a 77s graph rebuild), taking the control-plane
            # keepalive down with it.
            #
            # The factory is re-invoked INSIDE the worker thread rather than
            # capturing the connection above. get_db_connection is thread-local, so
            # this hands the thread its own handle; passing the loop thread's
            # connection across would silently reinstate the cross-thread sharing
            # that caused the 2026-07-30 transaction corruption in the first place.
            # R-N154 L3: a cancel (a park, a stop) that lands while the claim is in its thread used to lose the
            # claimed row: the thread's UPDATE still landed, nobody ran the job, and it sat 'running' until its
            # lease ran out (300 s, 1800 s on the long lane). Whichever side comes second hands it back.
            handoff = {"cancelled": False, "job": None}
            handoff_lock = threading.Lock()

            def _claim() -> Optional[Dict[str, Any]]:
                own = conn_factory()
                if own is None:
                    return None
                claimed = claim_next_job(
                    own, lease_owner=_lease_owner, kinds=_claimable_kinds(own, kinds_fn()), lease_seconds=lease_seconds
                )
                _note_queued(own, label, kinds_fn())
                with handoff_lock:
                    late = handoff["cancelled"]
                    handoff["job"] = None if late else claimed
                if late and claimed is not None:
                    requeue_job(own, str(claimed["job_id"]))
                    return None
                return claimed

            try:
                job = await asyncio.to_thread(_claim)
            except asyncio.CancelledError:
                with handoff_lock:
                    handoff["cancelled"] = True
                    orphan, handoff["job"] = handoff["job"], None
                if orphan is not None:
                    try:
                        await asyncio.wait_for(
                            _requeue_stopped_jobs(conn_factory, [orphan], "claim cancelled by a stop"), timeout=2.0
                        )
                    except Exception as exc:  # noqa: BLE001 -- best-effort on the way out
                        logger.debug("requeue of a cancelled claim failed: %s", exc)
                raise
            if job is None:
                await asyncio.sleep(idle_delay)
                # Ease off while nothing is queued; snap back the moment work lands.
                idle_delay = min(idle_delay * 1.5, max_idle_seconds)
                continue
            idle_delay = idle_seconds
            try:
                await process_job(conn_factory, job)
            except Exception as exc:  # noqa: BLE001
                logger.warning("%s worker loop error: %s", label, exc, exc_info=exc)
                try:
                    await _run_db(conn_factory, fail_job, str(job["job_id"]), error=str(exc))
                except Exception:  # noqa: BLE001
                    pass
        except asyncio.CancelledError:
            raise
        except ShutdownInterrupt as stop:
            # process_job requeued the job the stop interrupted; this worker is
            # done until the next startup starts another.
            logger.info("%s worker stopping: %s", label, stop)
            return
        except Exception as exc:  # noqa: BLE001
            # The claim used to sit OUTSIDE any try: on 2026-08-07 a "database
            # is locked" that outlived claim_next_job's bounded busy-retries
            # killed this task with an unretrieved exception, and the queue
            # silently stopped draining. Nothing that happens in one iteration
            # is allowed to end the loop — back off and try again.
            if is_busy_error(exc):
                logger.info("%s claim found the database locked; backing off: %s", label, exc)
            else:
                logger.warning("%s worker loop error: %s", label, exc, exc_info=exc)
            await asyncio.sleep(idle_delay)
            idle_delay = min(idle_delay * 1.5, max_idle_seconds)


def _create_task_outside_the_request(loop: asyncio.AbstractEventLoop, coro: Awaitable[Any]) -> asyncio.Task:
    """Create a long-lived task in an EMPTY contextvars context.

    ``create_task`` copies the caller's context, and this worker is started from
    inside request handlers (``app_ingest``, ``start_ingestion``, …). Every
    contextvar the engine defines is request-scoped: the channel-verified
    principal (``topos/principal.py``), the owner-socket transport marker
    (``topos/uds.py``), the write gate's deferred-commit flag, the query caches.
    A worker that inherits them runs every later job — for every caller — as
    whichever request happened to start it: an ``owner_app`` or ``cp_relay``
    principal that ``uma_authority`` reads, a "uds" transport, commits deferred
    by a batch that has long finished.
    """
    return contextvars.Context().run(loop.create_task, coro)


def start_pipeline_worker(conn_factory: Callable[[], Any]) -> None:
    """Start the async pipeline worker loops once per process.

    Three loops: the general queue, a lane dedicated to the long-running kinds,
    and one for the embeddings catch-up. They are started and stopped together
    and guarded by the same lock, so every existing caller of this function
    keeps working unchanged. All start outside the calling request's context
    (see ``_create_task_outside_the_request``).
    """
    global _worker_task, _long_worker_task, _catchup_worker_task
    if not _enabled() or pipeline_parked():
        return
    with _worker_lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if _worker_task is None or _worker_task.done():
            _worker_task = _create_task_outside_the_request(loop, _worker_loop(conn_factory))
        # Checked independently of the general loop: an older process may have
        # started only the general one, and a half-started pair must be able to
        # finish starting rather than being skipped by a single combined guard.
        if _long_worker_task is None or _long_worker_task.done():
            _long_worker_task = _create_task_outside_the_request(
                loop,
                _worker_loop(
                    conn_factory,
                    kinds_fn=_long_running_kinds,
                    sweep_debts=False,
                    label="pipeline-long",
                    lease_seconds=LONG_JOB_LEASE_SECONDS,
                    idle_seconds=_LONG_IDLE_POLL_SECONDS,
                    max_idle_seconds=_LONG_MAX_POLL_SECONDS,
                )
            )
        if _catchup_worker_task is None or _catchup_worker_task.done():
            # The long lane's idle cadence: a catch-up is queued a few times in
            # its life, and the next batch is claimed at once because a loop
            # that just ran a job claims again without sleeping. The default
            # lease covers a batch (seconds; a cold model load included).
            _catchup_worker_task = _create_task_outside_the_request(
                loop,
                _worker_loop(
                    conn_factory,
                    kinds_fn=_catchup_kinds,
                    sweep_debts=False,
                    label="pipeline-catchup",
                    idle_seconds=_LONG_IDLE_POLL_SECONDS,
                    max_idle_seconds=_LONG_MAX_POLL_SECONDS,
                )
            )


async def _cancel_worker_task(task: Optional[asyncio.Task]) -> None:
    """Cancel one worker task, tolerating a task from an already-closed loop."""
    if task is None or task.done():
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        return
    if task.get_loop() is not running:
        # Belongs to an earlier app instance's loop, which is already closed:
        # awaiting it here raises "attached to a different loop". Dropping the
        # reference by the caller is both all we can do and all that is needed —
        # a closed loop is not running it.
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:  # noqa: BLE001 — teardown never raises
        pass


async def stop_pipeline_worker() -> None:
    """Cancel the worker loops started by :func:`start_pipeline_worker`.

    Without this the task outlived its app. ``start_pipeline_worker`` skips when
    the task is not ``done()``, and a task left pending on a closed loop never
    becomes done — so the FIRST app instance in a process owned the worker
    forever and every later one silently ran without one. Clearing the globals is
    the part that matters; the cancel just stops a live loop from writing during
    the next app's startup.

    All loops are cleared under one lock acquisition, so a teardown can never
    leave a lane running against a closed app.
    """
    global _worker_task, _long_worker_task, _catchup_worker_task
    with _worker_lock:
        task = _worker_task
        long_task = _long_worker_task
        catchup_task = _catchup_worker_task
        _worker_task = None
        _long_worker_task = None
        _catchup_worker_task = None
    await _cancel_worker_task(task)
    await _cancel_worker_task(long_task)
    await _cancel_worker_task(catchup_task)


#: BL-168: the runtime generation whose stop parked the queue (``park_pipeline_worker``), or None.
_parked_generation: Any = None


def pipeline_parked() -> bool:
    """True while the run that parked the queue is still the current one: from a stop until the next startup."""
    from ..runtime_shutdown import current_generation

    parked = _parked_generation
    return parked is not None and parked is current_generation()


async def park_pipeline_worker(generation: Any = None) -> None:
    """BL-168: on a stop, hand the held job back and keep the queue still for the rest of this run.

    The worker loops are cancelled (``stop_pipeline_worker``); the job a loop held is requeued, not failed, so the
    next start runs it at once (``process_job``'s cancel path). Until the next startup mints a new runtime
    generation no loop claims a job and ``start_pipeline_worker`` starts none, though requests that call it still
    arrive while uvicorn drains. Before this a stop left the held job running, and a request in the drain could
    start the loops again."""
    global _parked_generation
    from ..runtime_shutdown import current_generation

    _parked_generation = generation if generation is not None else current_generation()
    await stop_pipeline_worker()


def recover_pipeline_jobs(conn) -> int:
    if conn is None:
        return 0
    # Before recovery: a running row about to be requeued keeps its secrets in
    # memory rather than on disk.
    scrubbed = withhold_persisted_secrets(conn)
    if scrubbed:
        logger.info("withheld credentials from %d stored pipeline job payload(s)", scrubbed)
    # Before recovery too: a leftover row of a retired kind is closed, not requeued to wait for good.
    closed = close_retired_jobs(conn, RETIRED_KINDS)
    if closed:
        logger.info("closed %d pipeline job(s) of a retired kind", closed)
    return recover_stale_jobs(conn)


async def process_pending_jobs_once(conn_factory: Callable[[], Any], *, limit: int = 10) -> int:
    """Process up to ``limit`` queued jobs synchronously (for tests and repair tools)."""
    processed = 0
    if conn_factory() is None:
        return 0

    def _claim() -> Optional[Dict[str, Any]]:
        own = conn_factory()
        if own is None:
            return None
        # Both lanes: this helper means "drain what is runnable", and the
        # long-running kinds are runnable — they are merely given their own
        # worker in production so they cannot block the general queue.
        return claim_next_job(own, lease_owner=_lease_owner, kinds=_claimable_kinds(own, sorted(EXECUTORS)))

    for _ in range(max(1, int(limit))):
        job = await asyncio.to_thread(_claim)
        if job is None:
            break
        await process_job(conn_factory, job)
        processed += 1
    return processed
