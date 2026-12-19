"""Control-plane ws handlers for the tool-RAG substrate (PLAN_AGENT_QUALITY M2/M3).

The react-app reaches the node through the CP's HTTP→ws bridge, so the tool
index/retrieve endpoints need message-type handlers in addition to the direct
FastAPI routes in ``topos/api/tool_index.py``. Both wrap the same core module.

Embedding is blocking (HF inference), so the work runs on a worker thread through
``run_db_read``/``run_db_write``, which hand it that thread's OWN connection (one
Connection, one thread — see ``topos.core.state.get_db_connection``).
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional

from .common import logger, run_db_read, run_db_write
from .registry import handles


@handles("tools_index")
async def handle_tools_index(message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    req_id = message.get("id")
    if not req_id:
        return None
    payload = message.get("payload") or {}
    tools = payload.get("tools") or []
    prune_missing = bool(payload.get("prune_missing"))
    specs = [
        {
            "name": str((t or {}).get("name") or ""),
            "description": str((t or {}).get("description") or ""),
            "connector_id": (t or {}).get("connector_id"),
        }
        for t in tools
        if isinstance(t, dict) and str((t or {}).get("name") or "").strip()
    ]
    if not specs and not prune_missing:
        return {"id": req_id, "status": "error", "error": "tools must be a non-empty list"}
    try:
        from ...features.signal.tool_index import index_tools

        result = await run_db_write(index_tools, specs, prune_missing=prune_missing)
        return {"id": req_id, "status": "ok", "payload": result}
    except Exception as exc:  # noqa: BLE001
        logger.error("[TOOL_INDEX] tools_index error: %s", exc)
        return {"id": req_id, "status": "error", "error": str(exc)}


@handles("tools_retrieve")
async def handle_tools_retrieve(message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    req_id = message.get("id")
    if not req_id:
        return None
    payload = message.get("payload") or {}
    query = str(payload.get("query") or "").strip()
    if not query:
        return {"id": req_id, "status": "error", "error": "query is required"}
    # Per-connector identity-tool override (PLAN_HELP_NUDGE A2).
    raw_identity = payload.get("identity_tools")
    identity_tools = (
        [str(n) for n in raw_identity if str(n or "").strip()]
        if isinstance(raw_identity, list)
        else []
    )
    try:
        from ...features.signal.tool_index import retrieve_tools

        # Shadow-observe the owner's text HERE, not only at query time. This handler is
        # the earliest per-turn event carrying the raw message, and — unlike
        # QueryPipeline.execute — it fires whether or not the turn goes on to query
        # anything. Turns that retrieve tools and then query nothing were invisible to
        # the shadow, and they are where the interesting failures are (2026-08-17: three
        # of four turns in one session). Concurrent with retrieval, so it costs no
        # wall-clock; never raises; off unless the operator armed it.
        from ...query.scope_shadow import observe_turn

        # return_exceptions=True is load-bearing: observe_turn swallows its own failures
        # today, but "telemetry may cost a millisecond, never the turn" must not depend on
        # a promise made in another module. Without it, a raising hook fails retrieval.
        result, observed = await asyncio.gather(
            run_db_read(
                retrieve_tools,
                query,
                connector_scope=payload.get("connector_scope"),
                k=int(payload.get("k") or 8),
                extra_identity_names=identity_tools,
            ),
            asyncio.to_thread(observe_turn, query),
            return_exceptions=True,
        )
        if isinstance(observed, BaseException):
            logger.debug("[TOOL_INDEX] scope shadow turn observation failed: %s", observed)
        if isinstance(result, BaseException):
            raise result
        return {"id": req_id, "status": "ok", "payload": result}
    except Exception as exc:  # noqa: BLE001
        logger.error("[TOOL_INDEX] tools_retrieve error: %s", exc)
        return {"id": req_id, "status": "error", "error": str(exc)}


@handles("tools_index_status")
async def handle_tools_index_status(message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    req_id = message.get("id")
    if not req_id:
        return None
    try:
        from ...features.signal.tool_index import index_status

        result = await run_db_read(index_status)
        return {"id": req_id, "status": "ok", "payload": result}
    except Exception as exc:  # noqa: BLE001
        logger.error("[TOOL_INDEX] tools_index_status error: %s", exc)
        return {"id": req_id, "status": "error", "error": str(exc)}


@handles("scope_route")
async def handle_scope_route(message: Dict[str, Any]) -> Dict[str, Any]:
    from ...query.scope_classifier import home_scope_routes

    query = (message.get("payload") or {}).get("query")
    scopes = []
    if isinstance(query, str) and 0 < len(query.strip()) <= 8192:
        try:
            scopes = await asyncio.to_thread(home_scope_routes, query)
        except Exception:
            logger.warning("Horos unavailable for Home routing", exc_info=True)
    return {"id": message.get("id"), "status": "ok", "payload": {"scopes": scopes}}
