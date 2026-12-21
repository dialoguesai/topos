from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import sys
import threading

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .api.local_pushers import LocalPusherCORS

from .__version__ import __version__
from .api import (
    agent_dispatch as agent_dispatch_routes,
    analytics as analytics_routes,
    connected_apps as connected_apps_routes,
    app_registry as app_registry_routes,
    backup as backup_routes,
    compute_remote as compute_remote_routes,
    conversation_context as conversation_context_routes,
    engine_run as engine_run_routes,
    data_commit as data_commit_routes,
    db as db_routes,
    device as device_routes,
    diagnostics as diagnostics_routes,
    enrichment as enrichment_routes,
    health as health_routes,
    ingestion_compat as ingestion_compat_routes,
    ingestion_api as ingestion_routes,
    ingestion_sources as ingestion_sources_routes,
    local_pushers as local_pusher_routes,
    permissions_ai_chat_capture as permissions_ai_chat_capture_routes,
    permissions_capture_receipts as permissions_capture_receipts_routes,
    permissions_source_installs as permissions_source_installs_routes,
    permissions_identity as permissions_identity_routes,
    permissions_ingestion as permissions_ingestion_routes,
    permissions_search_maintenance as permissions_search_maintenance_routes,
    permissions_native_probe as permissions_native_probe_routes,
    intelligence_lifecycle as intelligence_lifecycle_routes,
    local_mcp as local_mcp_routes,
    llm as llm_routes,
    messenger_analytics as messenger_analytics_routes,
    query_api as query_routes,
    source_install as source_install_routes,
    source_scrub as source_scrub_routes,
    source_retention as source_retention_routes,
    owner_sources as owner_sources_routes,
    sources as sources_routes,
    sync as sync_routes,
    user_identity as user_identity_routes,
    usage as usage_routes,
    ui_config as ui_config_routes,
    data_explorer_table_prefs as data_explorer_table_prefs_routes,
    sanitization_ollama_config as sanitization_ollama_config_routes,
    disk_space_config as disk_space_config_routes,
    facts_llm_config as facts_llm_config_routes,
    verify_claim_model_config as verify_claim_model_config_routes,
    community_naming_config as community_naming_config_routes,
    signal_extraction_config as signal_extraction_config_routes,
    filter_lab as filter_lab_routes,
    enrichment_lab as enrichment_lab_routes,
    home_chat as home_chat_routes,
    privacy_disclose as privacy_disclose_routes,
    nsfw_maintenance as nsfw_maintenance_routes,
    signal as signal_routes,
    shell as shell_routes,
    tool_index as tool_index_routes,
    upgrades as upgrades_routes,
)
from .config.settings import settings
from .core.logging import align_uvicorn_loggers, configure_logging
from .diagnostics.sharing import DiagnosticsMeasurements
from .observability.http import TelemetryMiddleware
from .extensions import load_extensions
from .core import state
from .core.handlers import handle_control_plane_request

try:
    # AI-tool on-ramp, lane L1 (onramp/l1-access) adds these to auth.py: a 401 for an invalid or revoked agent
    # label whose body is {"error", "message"} at top level once the handler below is registered. At integration
    # this becomes a plain import; until L1 merges the guard keeps this tree importable.
    from .auth import AgentLabelRefused, agent_label_refusal_handler
except ImportError:  # pragma: no cover - L1 not merged into this tree
    AgentLabelRefused = agent_label_refusal_handler = None  # type: ignore[assignment]
from .control_plane_client import ControlPlaneClient
from .engine.registration import (
    build_engine_heartbeat_message_async,
    build_engine_register_message_async,
)
from .hosted_pool_lease import HostedPoolLeaseClient
from .idle_sleep import LocalRequestWakes
from .services.container import get_services
from .runtime_update import (
    start_runtime_update_monitor,
    start_update_hotkey_listener,
    stop_runtime_update_monitor,
)
from .startup_banner import emit_startup_banner
from .sync import SyncClient
from .sync_handlers import handle_sync_op

configure_logging()
load_extensions()
logger = logging.getLogger("topos.app")

#: How long shutdown waits for the upgrade-runner thread to notice its stop
#: event. Its waits poll in 50ms slices, so this only runs long if the thread is
#: already inside `run_pending_upgrades`.
_UPGRADE_JOIN_TIMEOUT_S = 10.0

#: Ceiling on the startup DB section (stage 9 migrations + source-install
#: rehydration). It runs on its own thread and startup awaits it; with no
#: timeout, a write gate held elsewhere turned that await into an unbounded
#: hang that surfaced only as the caller's lifespan timeout, naming no cause.
_STARTUP_DB_TIMEOUT_S = 20.0

app = FastAPI(
    title="Topos",
    description="Topos node: Topos Database (data plane) and Topos Engine (compute plane), typically co-deployed in this process.",
    version=__version__,
)

app.add_middleware(TelemetryMiddleware)
# Three in-memory totals for the owner's diagnostics preview (docs/DIAGNOSTICS_SHARING.md): nothing leaves the
# node, nothing is written to disk, and it reads no OpenTelemetry state.
app.add_middleware(DiagnosticsMeasurements)
# A local request ends a `disconnect` idle sleep (topos/idle_sleep.py). One attribute read while the node is awake.
app.add_middleware(LocalRequestWakes)


def _log_runtime_banner() -> None:
    if os.environ.get("TOPOS_STARTUP_BANNER_EMITTED", "").strip().lower() in {"1", "true", "yes"}:
        return
    emit_startup_banner(
        lambda line: print(line, flush=True),
        version=__version__,
        mode="uvicorn",
    )


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_origin_regex=settings.allowed_origin_regex,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
# Outermost: the pusher doors answer CORS for the exact extension origins the owner enrolled
# (api/local_pushers.py), read per request; every other path and origin falls through to the above.
app.add_middleware(LocalPusherCORS)

app.include_router(health_routes.router)
app.include_router(shell_routes.router)
app.include_router(upgrades_routes.router)
app.include_router(local_mcp_routes.router)
app.include_router(agent_dispatch_routes.router)  # AI-tool on-ramp: the agent's one door to the dispatcher (L2)
if AgentLabelRefused is not None:  # L1's 401 for a bad agent label, answered as {"error", "message"} (CONTRACTS §1.1)
    app.add_exception_handler(AgentLabelRefused, agent_label_refusal_handler)
app.include_router(llm_routes.router)
app.include_router(db_routes.router)
app.include_router(sync_routes.router)
app.include_router(device_routes.router)
app.include_router(diagnostics_routes.router)
app.include_router(backup_routes.router)
app.include_router(analytics_routes.router)
app.include_router(sources_routes.router)
app.include_router(conversation_context_routes.router, prefix="/v1")
app.include_router(source_install_routes.router, prefix="/v1")
app.include_router(source_scrub_routes.router, prefix="/v1")
app.include_router(intelligence_lifecycle_routes.router, prefix="/v1")
app.include_router(app_registry_routes.router)
app.include_router(ingestion_compat_routes.router)
app.include_router(enrichment_routes.router, prefix="/v1")
app.include_router(signal_routes.router, prefix="/v1")
app.include_router(connected_apps_routes.router, prefix="/v1")
app.include_router(ingestion_routes.router, prefix="/v1")
app.include_router(ingestion_sources_routes.router)
app.include_router(local_pusher_routes.router)  # local pushers: batch write + me (local_pushers.py)
app.include_router(permissions_ingestion_routes.router)
app.include_router(permissions_identity_routes.router)
app.include_router(permissions_ai_chat_capture_routes.router)
app.include_router(permissions_capture_receipts_routes.router)
app.include_router(permissions_source_installs_routes.router)
app.include_router(permissions_search_maintenance_routes.router)
app.include_router(permissions_native_probe_routes.router)
app.include_router(query_routes.router, prefix="/v1")
app.include_router(messenger_analytics_routes.router, prefix="/v1")
app.include_router(usage_routes.router)
app.include_router(ui_config_routes.router)
app.include_router(data_explorer_table_prefs_routes.router)
app.include_router(user_identity_routes.router)
app.include_router(sanitization_ollama_config_routes.router)
app.include_router(disk_space_config_routes.router)
app.include_router(facts_llm_config_routes.router)
app.include_router(verify_claim_model_config_routes.router)
app.include_router(community_naming_config_routes.router)
app.include_router(signal_extraction_config_routes.router)
app.include_router(filter_lab_routes.router)
app.include_router(enrichment_lab_routes.router)
app.include_router(home_chat_routes.router)
app.include_router(privacy_disclose_routes.router)
app.include_router(nsfw_maintenance_routes.router)
app.include_router(source_retention_routes.router)
app.include_router(owner_sources_routes.router)
app.include_router(compute_remote_routes.router)
app.include_router(engine_run_routes.router)
app.include_router(data_commit_routes.router)
app.include_router(tool_index_routes.router)


def _warm_scope_shadow() -> None:
    """Load the scope head before traffic, if shadow is armed. Never raises."""
    try:
        from .query.scope_shadow import warm

        warm()
    except Exception:  # noqa: BLE001 — telemetry must never block startup
        logger.debug("scope shadow warm skipped", exc_info=True)


def _spawn_background(coro, *, name: str) -> "asyncio.Task":
    """Start a startup task and keep a handle so shutdown can cancel it.

    Every fire-and-forget `asyncio.create_task` in startup used to outlive its
    app. In-process that meant a task still writing while the NEXT app instance
    ran its startup migrations, and the write-gate convoy that produced took
    exactly the SQLite busy_timeout (30s) — the same 30s as the test lifespan
    budget, which is why it surfaced as "App startup did not complete within
    30s" on whichever test happened to be starting.

    Also keeps a strong reference: the event loop only holds a weak one, so an
    untracked task can be garbage-collected mid-flight.
    """
    task = asyncio.create_task(coro, name=name)
    state.background_tasks.add(task)
    task.add_done_callback(state.background_tasks.discard)
    return task


async def _reap_background_tasks() -> None:
    """Cancel and await every task from :func:`_spawn_background`."""
    tasks = [t for t in state.background_tasks if not t.done()]
    state.background_tasks.clear()
    for task in tasks:
        task.cancel()
    for task in tasks:
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001 — teardown never raises
            logger.debug("background task %s ended with %s", task.get_name(), exc)


async def _reap_upgrade_runner(timeout_s: float = _UPGRADE_JOIN_TIMEOUT_S) -> None:
    """Stop the upgrade runner thread and wait for it to actually exit."""
    stop = state.upgrade_runner_stop
    thread = state.upgrade_runner_thread
    state.upgrade_runner_stop = None
    state.upgrade_runner_thread = None
    if stop is not None:
        stop.set()
    if thread is None or not thread.is_alive():
        return
    # Joined off the loop: the thread may be mid-`run_pending_upgrades`, and a
    # blocking join here would stall every coroutine for as long as that takes.
    await asyncio.to_thread(thread.join, timeout_s)
    if thread.is_alive():
        # Daemon thread, so it cannot block interpreter exit — but it CAN still
        # be writing, so say so rather than let the next startup discover it as
        # an unexplained lock.
        logger.warning(
            "upgrade runner thread did not exit within %.1fs; it may still hold "
            "the write gate",
            timeout_s,
        )


async def _reap_rebuild_children(grace_s: float = 2.0) -> None:
    """Stop any entity-graph rebuild child this process started.

    The child is a separate process writing the same database, and nothing
    else stops it: the supervisor signals the node's pid only. Left alone it
    ran on after the node exited, holding the rebuild lock (eight node starts
    on 2026-09-08 found one), and a rebuild awaited through asyncio.to_thread
    held this process's exit in asyncio.run until the child finished.
    """
    from .features.entities.rebuild_subprocess import stop_rebuild_children

    try:
        stopped = await asyncio.to_thread(stop_rebuild_children, grace_s)
    except Exception as exc:  # noqa: BLE001 — teardown never raises
        logger.warning("could not stop graph rebuild subprocess at shutdown: %s", exc)
        return
    if stopped:
        logger.info("stopped %d graph rebuild subprocess(es) at shutdown", stopped)


@app.on_event("startup")
async def startup_event() -> None:
    from .runtime_shutdown import begin_runtime, install_shutdown_signal_hooks
    from .storage.db.migrations.backup_custody import hand_backups_to_the_disk_floor

    # Mint this run's generation rather than clearing a shared flag. Clearing
    # would un-stop a previous run's still-draining workers; a fresh generation
    # leaves theirs retired and gives this run its own.
    begin_runtime("app_startup")
    install_shutdown_signal_hooks()
    # The last run's shutdown closed the graph-rebuild spawn gate; this run may
    # rebuild again. And a stop request ends rebuild children at the signal,
    # not only in shutdown_event, which an in-flight rebuild request can keep
    # uvicorn from ever reaching (see rebuild_subprocess.signal_rebuild_children).
    from .features.entities.rebuild_subprocess import (
        allow_rebuild_children,
        signal_rebuild_children,
    )
    from .runtime_shutdown import add_shutdown_listener

    allow_rebuild_children()
    add_shutdown_listener(signal_rebuild_children)
    # BL-168: the stop's own steps (control-plane client first, the ingestion queue parked, the permissions
    # runtime's background work stopped) start at the signal, not when uvicorn's drain reaches shutdown_event.
    from . import node_stop

    node_stop.bind_loop(asyncio.get_running_loop())
    # NR166 R3b: with attribution on, the log says what this loop was in whenever it has not run for a second.
    from .permissions_v2 import loop_lag

    loop_lag.watch(asyncio.get_running_loop(), "app")
    from .storage.db import write_gate as _write_gate

    _write_gate.name_event_loop(asyncio.get_running_loop(), "app")   # its on-loop warning says which loop
    node_stop.set_background_reaper(_reap_background_tasks)
    add_shutdown_listener(node_stop.begin_stop)
    # This process holds the database, so its backups are the ones the model
    # manager may spend before it evicts a model. The disk floor never resolves
    # that directory for itself — on a split node it runs beside the models, on
    # a machine whose ~/.topos would belong to somebody else (SYS-node I1).
    hand_backups_to_the_disk_floor()
    align_uvicorn_loggers()
    _log_runtime_banner()
    logger.info("CORS allowed origins: %s", settings.allowed_origins)
    if settings.allowed_origin_regex:
        logger.info("CORS allowed origin regex: %s", settings.allowed_origin_regex)
    logger.info("Runtime Python executable: %s", sys.executable)
    logger.info(
        "Runtime deps available: transformers=%s torch=%s",
        bool(importlib.util.find_spec("transformers")),
        bool(importlib.util.find_spec("torch")),
    )
    from .runtime_platform import log_platform_problems

    log_platform_problems(logger)
    # Bound torch's thread pools BEFORE the first model loads. Torch's intra-op pool is
    # one thread per core (twenty-six here); each can need the GIL to refcount a
    # Python-owned tensor, and on 2026-08-15 that deadlocked the event loop twelve
    # times (TensorImpl::incref_pyobject -> gil_scoped_acquire -> take_gil).
    # A node that sleeps when idle leaves this to the first model it loads (torch_runtime.at_start,
    # TOPOS_TORCH_AT_START): the model cache bounds the pools before every load, so the order above still holds.
    try:
        from .engine.torch_runtime import at_start as _torch_at_start, configure as _configure_torch

        if _torch_at_start():
            _configure_torch()
        else:
            logger.info("torch is not imported at startup; the first model load bounds its threads")
    except Exception:  # noqa: BLE001 — never block startup on a tuning call
        logger.debug("torch runtime configuration skipped", exc_info=True)
    from . import start_gate

    # Scope-shadow warm, deliberately HERE: before any request and before the accelerator
    # models load. Loading the head mid-request instead put a 265 MB load in flight next
    # to live Metal work. No-ops unless shadow is armed; never raises.
    # With the start gate on it waits its turn instead (topos/start_gate.py): the gate lets it go only once no
    # request has been in hand for the quiet time, which is the same "not next to a request" by another route.
    if start_gate.enabled():
        async def _warm_scope_shadow_after_the_gate() -> None:
            await start_gate.wait_async("scope_shadow")
            await asyncio.to_thread(_warm_scope_shadow)

        _spawn_background(_warm_scope_shadow_after_the_gate(), name="startup-scope-shadow")
    else:
        await asyncio.to_thread(_warm_scope_shadow)
    # Tests may inject an in-memory connection before startup.
    # Avoid initializing file-backed services in that case.
    if state.db_conn is None:
        _ = get_services()
    # Stage 9 migrations and source-install rehydration both take the DB write
    # gate; holding it on the event-loop thread stalls every coroutine —
    # including the control-plane keepalive — for the whole hold ([WRITE_GATE]
    # loop-thread diagnostic). Both sections run sequentially on ONE dedicated
    # worker thread with that thread's own connection. Two separate
    # asyncio.to_thread hops destabilized the suite on 2026-08-08: pool
    # threads cached extra connections, and a cancelled await abandoned work
    # mid-flight with no owner to clean up. The thread rolls back any open
    # transaction and closes its connection in `finally`, so even a cancelled
    # startup (asgi-lifespan timeout in tests) cannot strand a transaction
    # that poisons later writers with "database is locked".
    startup_db_done = asyncio.Event()
    _loop = asyncio.get_running_loop()

    def _startup_db_work() -> None:
        from .core import state as _state
        from .core.state import close_thread_db_connection, get_db_connection
        from .storage.db.migrations.stage9_column_renames import run_stage9_migrations
        from .storage.db.write_gate import with_db_write

        conn: object = None

        def _rollback_open_txn() -> None:
            # Gated: on an injected shared connection (tests) an ungated
            # rollback could interleave with another thread's writes.
            try:
                if conn is not None and getattr(conn, "in_transaction", False):
                    with with_db_write():
                        if getattr(conn, "in_transaction", False):
                            conn.rollback()
            except Exception:  # noqa: BLE001 — cleanup must never raise
                pass

        try:
            try:
                # Respect pre-injected test connections; avoid replacing test
                # DB handles during startup.
                conn = _state.db_conn if _state.db_conn is not None else get_db_connection()
                if conn is not None:
                    # run_stage9_migrations executes + commits ALTERs without
                    # managing the gate — hold it around the whole call
                    # (write_gate lock-order inversion; migration entry point
                    # outside the gated runner).
                    with with_db_write():
                        result = run_stage9_migrations(conn)
                    if result.get("applied"):
                        logger.info(
                            "Stage 9 migrations applied at startup: %d renames", len(result["applied"])
                        )
            except Exception as e:  # noqa: BLE001
                _rollback_open_txn()
                logger.debug("Stage 9 migrations at startup (non-fatal): %s", e)
            try:
                from .sources import install_service

                # Resolves its own connection — on this thread that is the
                # same per-thread (or injected) connection stage9 used.
                summary = install_service.rehydrate_active_installs_runtime()
                if summary.get("rehydrated"):
                    logger.info(
                        "Rehydrated active source installs at startup: active=%s rehydrated=%s failed=%s",
                        summary.get("active_installs"),
                        summary.get("rehydrated"),
                        summary.get("failed"),
                    )
            except Exception as e:  # noqa: BLE001
                _rollback_open_txn()
                logger.warning("Active source install rehydration at startup failed (non-fatal): %s", e)
        finally:
            _rollback_open_txn()
            # Drop this thread's cached connection (no-op for injected/owner
            # handles); close() also rolls back anything still open on it.
            close_thread_db_connection()
            try:
                _loop.call_soon_threadsafe(startup_db_done.set)
            except RuntimeError:
                pass  # Loop already closed (cancelled startup) — nobody is waiting.

    threading.Thread(target=_startup_db_work, name="topos-startup-db", daemon=True).start()
    # Bounded, and it says who to blame. Unbounded, a write gate held by anything
    # else (an earlier app instance's upgrade runner, a stuck transaction) made
    # this await hang until the CALLER's timeout fired — in tests a bare
    # "App startup did not complete within 30s" that pointed at the event loop
    # while the real holder went unnamed. Startup continues on timeout: stage 9
    # and rehydration are both non-fatal, and the thread cleans up after itself.
    try:
        await asyncio.wait_for(startup_db_done.wait(), timeout=_STARTUP_DB_TIMEOUT_S)
    except asyncio.TimeoutError:
        from .storage.db.write_gate import describe_gate_holder

        logger.warning(
            "Startup DB section (stage 9 + source-install rehydration) did not "
            "finish within %.0fs; continuing without it. Write gate: %s",
            _STARTUP_DB_TIMEOUT_S,
            describe_gate_holder(),
        )
    # Upgrade runner is armed later — after control-plane / local readiness —
    # so the React UI can fetch bootstrap data before enrichment reprocess
    # contends for SQLite / Ollama / MPS. See _arm_upgrade_runner below.
    try:
        from .core.state import get_db_connection as _get_conn_for_pipeline
        from .pipeline.job_runner import recover_pipeline_jobs, start_pipeline_worker
        from .features.entities.graph_refresh import reconcile_graph_on_startup

        _pipeline_conn = state.db_conn if state.db_conn is not None else _get_conn_for_pipeline()
        if _pipeline_conn is not None:
            # Recovery and the graph reconcile take the write gate — and the
            # reconcile can run a FULL rebuild (113s on 2026-08-07, executed on
            # the event loop, leaving the node unresponsive for the whole
            # startup). Run both on a worker thread with that thread's own
            # connection, off the critical startup path.
            async def _recover_and_reconcile() -> None:
                def _run() -> int:
                    own = state.db_conn if state.db_conn is not None else _get_conn_for_pipeline()
                    if own is None:
                        return 0
                    count = recover_pipeline_jobs(own)
                    reconcile_graph_on_startup(own)
                    return count

                try:
                    await start_gate.wait_async("pipeline_recovery")   # at once with the gate off
                    recovered = await asyncio.to_thread(_run)
                    if recovered:
                        logger.info("Recovered stale pipeline jobs on startup: count=%s", recovered)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Pipeline recovery/graph reconcile at startup failed (non-fatal): %s", exc)

            _spawn_background(_recover_and_reconcile(), name="startup-recover-reconcile")
            start_pipeline_worker(_get_conn_for_pipeline)
    except Exception as e:
        logger.warning("Pipeline worker at startup failed (non-fatal): %s", e)
    try:
        # The owner's automatic iMessage sync. The loop waits out startup, then
        # enqueues a since-last sync when a slot the owner chose comes due; it
        # does nothing on a node where nobody turned it on.
        from .core.state import get_db_connection as _get_conn_for_schedule
        from .ingestion.local_sync_schedule import start_scheduler as _start_local_sync_scheduler

        _start_local_sync_scheduler(_spawn_background, _get_conn_for_schedule)
    except Exception as e:  # noqa: BLE001
        logger.warning("Local sync scheduler at startup failed (non-fatal): %s", e)
    try:
        # The owner's automatic catch-up for fact packs (features.derivation.auto_catchup). The loop waits out
        # startup, then looks once a minute; with the owner's switch off (the default) a look reads one row.
        from .core.state import get_db_connection as _get_conn_for_packs_auto
        from .features.derivation.auto_catchup import start_scheduler as _start_packs_auto

        _start_packs_auto(_spawn_background, _get_conn_for_packs_auto)
    except Exception as e:  # noqa: BLE001
        logger.warning("Fact-pack automatic catch-up at startup failed (non-fatal): %s", type(e).__name__)
    try:
        # The NSFW tag sweep (disclosure.nsfw_tags): every canonical row with text is evaluated by the
        # explicit-wording rule, rows no tagger decided are tagged and classifier flags the rule does not
        # confirm are cleared, in bounded gated batches on a worker thread; then a re-check on an interval.
        # Keyed by the rule id, resumable, and it needs no owner command.
        from .core.state import get_db_connection as _get_conn_for_nsfw_tags
        from .disclosure.nsfw_tags import run_at_startup as _run_nsfw_tag_sweep

        _spawn_background(_run_nsfw_tag_sweep(_get_conn_for_nsfw_tags), name="startup-nsfw-tag-sweep")
    except Exception as e:  # noqa: BLE001
        logger.warning("NSFW tag sweep at startup failed (non-fatal): %s", type(e).__name__)
    try:
        # The PII disclosure sweep (disclosure.disclosure_sweep): every canonical row with text gets the privacy
        # layer's redacted copy, whatever path wrote it (the messenger sync and the snapshot lanes never ran the
        # pipeline's stage). The model runs off the gate, one bounded call at a time; resumable by the rows' own
        # hashes, keyed by the layer's version, and it needs no owner command.
        from .core.state import get_db_connection as _get_conn_for_disclosure
        from .disclosure.disclosure_sweep import run_at_startup as _run_disclosure_sweep

        _spawn_background(_run_disclosure_sweep(_get_conn_for_disclosure), name="startup-pii-disclosure-sweep")
    except Exception as e:  # noqa: BLE001
        logger.warning("PII disclosure sweep at startup failed (non-fatal): %s", type(e).__name__)
    try:
        # Owner decision 2: ring the control plane when the node's protection state moves, so it re-signs
        # the owner's unchanged grants without the owner's Sync click. Read-only; a no-op without the beta.
        # It starts at once, retrying the sharing runtime's load until it loads (N4 decision 1).
        from .permissions_v2.protection_doorbell import start_at_startup as _start_protection_doorbell

        _start_protection_doorbell()
    except Exception as e:  # noqa: BLE001
        logger.warning("Protection doorbell at startup failed (non-fatal): %s", type(e).__name__)
    try:
        # Permitted-set search refresh (restore dropped indexes, keep the window assessed).
        # Off unless its own flags are set; starts on a daemon thread after a delay.
        from .permissions_v2.refresh_loop import start_at_startup as _start_search_refresh

        _start_search_refresh()
    except Exception as e:  # noqa: BLE001
        logger.warning("Search refresh at startup failed (non-fatal): %s", type(e).__name__)
    try:
        # Unload an idle model when a node request is stuck waiting for the host to load another
        # (topos/local_serving.py: the 30-minute stall behind home chat's keep_alive).
        from . import local_serving

        _spawn_background(local_serving.watchdog(settings.engine_ollama_base_url), name="local-model-watchdog")
    except Exception as e:  # noqa: BLE001
        logger.warning("Local model watchdog at startup failed (non-fatal): %s", type(e).__name__)
    # The privacy filter's load ahead of any request: the setting, and never on a node that sleeps when idle
    # (sanitization.prewarm.at_startup). Decided HERE, not inside the task: a node that does not prewarm starts no
    # task at all, so its prewarm status stays at rest, exactly as it always has with the setting off. Left to the
    # task, the skip rewrote that status to "ready, 0 models of 0" on every start.
    _prewarm_at_start = bool(getattr(settings, "sanitization_prewarm_on_startup", True))
    if _prewarm_at_start:
        try:
            from .sanitization.prewarm import at_startup as _sanitization_prewarm_at_startup

            _prewarm_at_start = _sanitization_prewarm_at_startup()
        except Exception:  # noqa: BLE001 -- unreadable: the setting alone, as before
            logger.debug("sanitization prewarm decision unreadable; using the setting", exc_info=True)
    if _prewarm_at_start:
        async def _prewarm_sanitization() -> None:
            try:
                from .sanitization.prewarm import prewarm_sanitization_models

                await start_gate.wait_async("sanitization_prewarm")   # at once with the gate off
                await asyncio.to_thread(prewarm_sanitization_models)
            except Exception as prewarm_exc:  # noqa: BLE001
                logger.warning("Sanitization prewarm at startup failed (non-fatal): %s", prewarm_exc)

        _spawn_background(_prewarm_sanitization(), name="startup-prewarm-sanitization")

    if settings.local_only or settings.topos_control_plane_url:
        # Dual-mint (install-flow invariant): ensure an owner key exists so the
        # fabric's floors/stamps/tier resolution auto-activate on every node —
        # fresh or upgraded — with no manual step. Set it on the live settings
        # singleton too, so enforcement sees it THIS boot (settings loaded its
        # env before this mint could run). Account or not: the owner key is local.
        # A keyed node with NO control-plane URL is the test and dev configuration:
        # it keeps the legacy TCP bearer's write pass (auth.require_owner_unless_legacy),
        # so the mint stays off there exactly as it was.
        from .owner_key import ensure_owner_key

        _ok = ensure_owner_key()
        if _ok and not getattr(settings, "topos_owner_key", None):
            settings.topos_owner_key = _ok

        # P4: the owner socket — kernel-gated (0600) owner_app lane, no secret. It
        # used to start inside the control-plane block; a local-only node (no
        # account yet) needs it just the same, for `topos-node status`, the agents
        # and the plugin's MCP server.
        from .uds import start_uds_server

        start_uds_server(app)

    if settings.local_only:
        # No key, no lease: this Topos runs without an account (local_identity.py).
        # Mint the local owner and Topos ids so ingestion and queries have a scope;
        # `connection_info` moves the rows to the account when one is connected.
        try:
            from .local_identity import ensure_local_identity

            def _mint_local_identity() -> None:
                # Off the loop, on the worker thread's own connection: the write gate
                # warns when a write is taken on the event loop (1.5.44).
                from .core.state import close_thread_db_connection, get_db_connection

                try:
                    conn = get_db_connection()
                    if conn is not None:
                        ensure_local_identity(conn)
                finally:
                    close_thread_db_connection()

            await asyncio.to_thread(_mint_local_identity)
        except Exception as e:  # noqa: BLE001
            logger.warning("Local identity at startup failed (non-fatal): %s", type(e).__name__)
        # No control plane to register with: for the start gate this node is "registered" from here.
        start_gate.note_register()
        logger.info("Local-only mode: no account connected; the control plane is not contacted.")
    elif settings.topos_control_plane_url:
        if settings.hosted_pool_lease_enabled:
            try:
                state.hosted_pool_lease_client = HostedPoolLeaseClient(
                    control_plane_ws_url=settings.topos_control_plane_url
                )
                lease = await state.hosted_pool_lease_client.issue()
                settings.topos_key = lease.connector_key
                logger.info(
                    "Hosted pool lease issued key=%s... ttl=%ss",
                    lease.connector_key[:8],
                    lease.lease_ttl_seconds,
                )

                async def _lease_renew_loop() -> None:
                    while True:
                        try:
                            current = state.hosted_pool_lease_client.lease
                            ttl_seconds = int(current.lease_ttl_seconds) if current else 300
                            sleep_seconds = max(
                                15,
                                ttl_seconds - max(5, int(settings.hosted_pool_lease_renew_skew_seconds)),
                            )
                            await asyncio.sleep(sleep_seconds)
                            renewed = await state.hosted_pool_lease_client.renew()
                            logger.debug(
                                "Hosted pool lease renewed key=%s... expires_at=%s",
                                renewed.connector_key[:8],
                                renewed.lease_expires_at.isoformat() if renewed.lease_expires_at else "unknown",
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception as lease_exc:  # noqa: BLE001
                            logger.warning("Hosted pool lease renew failed: %s", lease_exc)
                            await asyncio.sleep(10.0)

                state.hosted_pool_lease_task = asyncio.create_task(_lease_renew_loop())
            except Exception as lease_exc:  # noqa: BLE001
                logger.error("Hosted pool lease issue failed: %s", lease_exc, exc_info=True)
                raise
        # Relay principal (P3): a message carrying a VERIFIED Ed25519 stamp
        # resolves to the CP's classification — a named third_party client
        # (enrollable, elevatable) or the owner's native surface. A message
        # with NO stamp keeps the CP_RELAY deferral: forwarded-id equality plus
        # the CP-side containment, byte-identical to pre-P3 behavior. A message
        # whose stamp is there but does not verify is refused (1.5.0, review
        # S4 M1), and a verified third party who is not this node's owner
        # reaches only the share doors (H1): see dispatch_relay_message.
        # Verification happens only on THIS channel — a stamp arriving over
        # local HTTP is never parsed. The stamp is resolved INSIDE the
        # dispatched coroutine — the client thread's contextvars do not cross
        # run_coroutine_threadsafe, a wrapper closure does.
        async def _relay_dispatch(message):
            from .core.handlers import dispatch_relay_message

            return await dispatch_relay_message(message)

        # P5: pin the CP's stamp verification key on first boot (TOFU over the
        # same TLS channel the relay already trusts). Threaded: a slow or down
        # CP must not delay startup; an existing pin is never overwritten. While
        # the node holds no key the thread tries again, backed off (1.5.0: a
        # stamp this node cannot check is refused, so "no key until the next
        # restart" would refuse every stamped frame until then); shutdown ends it.
        from .relay_stamp import start_first_pin

        start_first_pin()

        state.control_plane_client = ControlPlaneClient(
            control_plane_url=settings.topos_control_plane_url,
            api_key=str(settings.topos_key or ""),
            handler=_relay_dispatch,
            verify_ssl=settings.control_plane_verify_ssl,
        )
        # An accepted idle sleep with the `exit` action ends the node as a signal does, then asks the server to exit
        # (node_stop.request_exit). Off unless TOPOS_IDLE_SLEEP_SECONDS is above 0.
        state.control_plane_client.on_idle_exit = lambda: node_stop.request_exit("idle_sleep")

        # Seed before connecting so the first CP poll can fall back: a get_device_info the app loop does not answer
        # in 5 s is answered from this snapshot. The 5s snapshot path used to wait forever when this was empty.
        # Never on the storage walk: the first read after a start waits for the dbstat walk of the whole database
        # (up to 20 s, and a multi-GB file takes all of it), and from 1.5.30 every start kept the node off the
        # control plane that long, for a seed that was then dropped (the service answers a model, never a dict).
        # The seed has no sizes; the first real answer brings them, and the walk it needs starts here.
        try:
            seed = await get_services().device.get_device_info(context=None, wait_for_storage=False)
            seed_payload = seed.model_dump() if hasattr(seed, "model_dump") else seed
            if isinstance(seed_payload, dict) and seed_payload:
                state.control_plane_client.set_device_info_snapshot(seed_payload)
                logger.info("Device-info snapshot seeded before CP registration")
        except Exception as seed_exc:  # noqa: BLE001
            logger.warning("Device-info snapshot seed failed (non-fatal): %s", seed_exc)

        state.control_plane_client.start()
        if settings.wait_for_control_plane_on_startup:
            connected = await state.control_plane_client.wait_until_connected(
                timeout_s=settings.connection_readiness_timeout_seconds
            )
            if not connected:
                logger.warning(
                    "Control plane client did not become ready within %.1fs",
                    settings.connection_readiness_timeout_seconds,
                )
        async def _presence_loop() -> None:
            # Registration/heartbeat are unsolicited presence messages.
            # CP may ignore them in legacy mode; they are required for split-identity rollout scaffolding.
            await asyncio.sleep(0.1)
            while True:
                if state.control_plane_client:
                    await state.control_plane_client.send_message(
                        await build_engine_register_message_async()
                    )
                    break
                await asyncio.sleep(1.0)
            while True:
                await asyncio.sleep(30.0)
                if state.control_plane_client:
                    await state.control_plane_client.send_message(
                        await build_engine_heartbeat_message_async()
                    )

        state.engine_presence_task = asyncio.create_task(_presence_loop())
    start_runtime_update_monitor()
    start_update_hotkey_listener()
    try:
        # How the last run ended, as one word in the start report, and this run marked as running
        # (topos/stop_state.py). Beside the database this process actually has open, and never read by anything
        # that decides: a node behaves the same after a clean stop and after a kill.
        from . import stop_state
        from .core.state import get_db_connection as _get_conn_for_stop_record

        _stop_conn = state.db_conn if state.db_conn is not None else _get_conn_for_stop_record()
        state.stop_record_database = stop_state.database_of(_stop_conn) if _stop_conn is not None else None
        stop_state.at_start(state.stop_record_database)
    except Exception as e:  # noqa: BLE001
        logger.debug("Stop record at startup skipped (non-fatal): %s", type(e).__name__)
    try:
        # One log line saying what this start cost (topos/start_report.py): written when the start has settled, or
        # two minutes from here. Seconds, megabytes and counts only. Off with TOPOS_START_REPORT=off.
        from . import start_report

        start_report.settled_by(start_gate._report_settled)   # the gate's word with the gate on, else the report's
        start_report.note("gate", "on" if start_gate.enabled() else "off")
        if start_report.enabled():
            _spawn_background(start_report.watch(), name="start-report")
    except Exception as e:  # noqa: BLE001
        logger.warning("Start report at startup failed (non-fatal): %s", type(e).__name__)

    # Upgrade runner: plan/stamp cheaply, but defer heavy re-derivation until the
    # UI can bootstrap (CP connected + grace). Fresh installs stamp-and-skip.
    try:
        from .core.state import get_db_connection as _get_conn_for_upgrades
        from .upgrades.runner import (
            ready_timeout_seconds as _upgrade_ready_timeout,
            start_background as _start_upgrades,
            ui_grace_seconds as _upgrade_ui_grace,
        )

        _upgrade_conn = state.db_conn if state.db_conn is not None else _get_conn_for_upgrades()
        if _upgrade_conn is not None:
            _upgrade_ready = threading.Event()
            # Held in state so shutdown can stop this runner specifically. The
            # handle used to be discarded, so nothing could reap the thread even
            # if it wanted to.
            state.upgrade_runner_stop = threading.Event()
            # With the start gate on, "ready" is the gate letting the runner go, which already is the wait the
            # grace stood for; and the runner must not give up on "ready" before the gate's own ceiling.
            _gated = start_gate.enabled()
            state.upgrade_runner_thread = _start_upgrades(
                _upgrade_conn,
                ready_event=_upgrade_ready,
                ui_grace_s=0.0 if _gated else _upgrade_ui_grace(),
                ready_timeout_s=(_upgrade_ready_timeout() + start_gate.settle_max_seconds() + 60.0
                                 if _gated else _upgrade_ready_timeout()),
                stop_event=state.upgrade_runner_stop,
            )

            async def _signal_upgrade_ui_ready() -> None:
                try:
                    if state.control_plane_client is not None:
                        await state.control_plane_client.wait_until_connected(
                            timeout_s=_upgrade_ready_timeout()
                        )
                    await start_gate.wait_async("upgrades")   # at once with the gate off
                except Exception as ready_exc:  # noqa: BLE001
                    logger.debug("Upgrade UI-ready wait ended: %s", ready_exc)
                finally:
                    _upgrade_ready.set()

            _spawn_background(_signal_upgrade_ui_ready(), name="startup-upgrade-ui-ready")
    except Exception as e:
        logger.warning("Upgrade runner at startup failed (non-fatal): %s", e)

    if settings.enable_sync and settings.topos_user_id:
        state.sync_client = SyncClient(
            sync_url=settings.get_sync_url(),
            api_key=str(settings.topos_key or ""),
            user_id=settings.topos_user_id,
            dataset_id=f"{settings.topos_user_id}:{settings.topos_default_dataset_id}",
            on_op_received=handle_sync_op,
            verify_ssl=settings.control_plane_verify_ssl,
        )
        state.sync_client.start()
        if settings.wait_for_sync_on_startup:
            connected = await state.sync_client.wait_until_connected(
                timeout_s=settings.connection_readiness_timeout_seconds
            )
            if not connected:
                logger.warning(
                    "Sync client did not become ready within %.1fs",
                    settings.connection_readiness_timeout_seconds,
                )


@app.on_event("shutdown")
async def shutdown_event() -> None:
    from . import node_stop
    from .pipeline.job_runner import stop_pipeline_worker
    from .runtime_shutdown import current_generation, end_runtime

    # Wake cooperative workers (fact_llm / Ollama threads) before awaiting
    # network teardown so Ctrl+C does not wait out a full enrichment batch.
    run = current_generation()
    run.request_stop("app_shutdown")
    # BL-168: the control-plane client closes first, then the ingestion queue
    # is parked (the held job requeued) and the permissions runtime's background
    # work stopped. The same task when a signal or the tray already began it.
    # Before end_runtime, so the queue is parked under THIS run's generation.
    await node_stop.stop_now(run)
    # The control-plane client is closed, so no query can arrive: give the serve-span writer
    # a bounded moment to land the last queries' rows (its own per-thread connection; nothing
    # here closes it). Off the loop, because what it waits for is the write gate.
    try:
        from .serve.spans import drain_for_shutdown

        await asyncio.to_thread(drain_for_shutdown, 2.0)
    except Exception as exc:  # noqa: BLE001 — telemetry must never hold a stop
        logger.debug("serve span drain at shutdown skipped: %s", exc)
    # end_runtime retires THIS run's generation — its workers stop for good —
    # and installs a fresh one, so anything that runs later in this process
    # (another app run, a CLI command, the next test) does not inherit a
    # "shutting down" that belongs to a run which has already finished.
    end_runtime("app_shutdown")
    # Retiring the generation says "stop"; the handles below are how we WAIT for
    # them to actually be gone. That distinction is the whole point: the next
    # app's startup migrates the same database, so "asked to stop" is not good
    # enough — a writer still draining takes the write gate and stalls it.
    # Reaped before the network teardown below, because these are the writers.
    if state.upgrade_runner_stop is not None:
        state.upgrade_runner_stop.set()
    # Rebuild children were stopped first inside stop_now (after the control-
    # plane client), because it unblocks the rest: a background task awaiting a
    # rebuild through asyncio.to_thread is stuck until the child dies, however
    # it is cancelled.
    await _reap_background_tasks()
    await stop_pipeline_worker()
    await _reap_upgrade_runner()
    await stop_runtime_update_monitor()
    if state.engine_presence_task:
        state.engine_presence_task.cancel()
        try:
            await state.engine_presence_task
        except asyncio.CancelledError:
            pass
        state.engine_presence_task = None
    # The control-plane client was stopped first, by node_stop.stop_now above.
    # The first-pin thread waits between tries; tell it the app is gone (never blocks).
    from .relay_stamp import stop_first_pin

    stop_first_pin()
    if state.hosted_pool_lease_task:
        state.hosted_pool_lease_task.cancel()
        try:
            await state.hosted_pool_lease_task
        except asyncio.CancelledError:
            pass
        state.hosted_pool_lease_task = None
    if state.hosted_pool_lease_client:
        await state.hosted_pool_lease_client.revoke()
        state.hosted_pool_lease_client = None
    if state.sync_client:
        await state.sync_client.stop()
    # Again, last: a worker drained above could have started a rebuild after the
    # first pass, and one awaited from an executor thread would hold exit open.
    await _reap_rebuild_children()
    # A clean stop's own last step (topos/stop_state.py): the writers above have stopped, so the write-ahead log is
    # folded back and truncated (at most two seconds; TOPOS_STOP_CHECKPOINT=off skips it), and the record beside the
    # database says this run ended cleanly. Off the loop. A process that never gets here leaves "running" behind.
    try:
        from . import stop_state

        _stopped_database, state.stop_record_database = state.stop_record_database, None
        if _stopped_database is not None:
            await asyncio.to_thread(stop_state.at_clean_stop, run.reason, _stopped_database)
    except Exception as exc:  # noqa: BLE001 -- a stop goes on whatever happens here
        logger.debug("clean stop record skipped: %s", type(exc).__name__)
