"""Owner-authenticated signal read APIs (Phase 2)."""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StrictBool

from ..auth import require_api_key, resolve_request_principal
from ..features.signal.service import get_signal_service

logger = logging.getLogger("topos.api.signal")

def require_signal_owner(principal=Depends(resolve_request_principal)):
    from ..principal import OWNER_APP

    if getattr(principal, "cls", None) != OWNER_APP:
        raise HTTPException(status_code=403, detail="owner_mode_required")
    return principal


router = APIRouter(prefix="/signal", tags=["signal"], dependencies=[Depends(require_signal_owner)])


def _probe_adapters():
    from ..storage.adapters.factory import AdapterFactory

    try:
        return AdapterFactory.from_runtime()
    except Exception:
        return AdapterFactory.create("memory")


def _check_tier_vector() -> None:
    try:
        _probe_adapters().vector
    except Exception as exc:
        raise HTTPException(status_code=503, detail={"error": "tier.vector_unavailable"}) from exc


def _check_tier_graph() -> None:
    try:
        _probe_adapters().graph
    except Exception as exc:
        raise HTTPException(status_code=503, detail={"error": "tier.graph_unavailable"}) from exc


@router.get("/vectors/search")
async def search_signal_vectors(
    _api_key: str = Depends(require_api_key),
    q: str = Query(..., min_length=1, max_length=2000),
    limit: int = Query(20, ge=1, le=100),
    source_id: Optional[str] = None,
    dimension: Optional[str] = None,
    model: Optional[str] = None,
    mode: str = Query("hybrid", pattern="^(vector|hybrid)$"),
    event_after: Optional[str] = None,
    event_before: Optional[str] = None,
    hydrate: bool = Query(False),
):
    """
    Semantic search over stored embeddings (metadata + similarity score; no raw vectors).

    Example: {"query": "project planning", "items": [{"embedding_id": "...", "similarity": 0.82}]}
    """
    import asyncio

    _check_tier_vector()
    service = get_signal_service()
    return await asyncio.to_thread(
        service.search_vectors,
        query=q,
        limit=limit,
        source_id=source_id,
        dimension=dimension,
        model=model,
        mode=mode,
        event_after=event_after,
        event_before=event_before,
        hydrate=hydrate,
    )


@router.get("/vectors/source-text")
async def get_vector_source_text(
    _api_key: str = Depends(require_api_key),
    record_id: str = Query(..., min_length=1),
):
    """Full canonical message text for a vector record_id (message_id)."""
    _check_tier_vector()
    service = get_signal_service()
    return service.get_vector_source_text(record_id=record_id)


@router.get("/vectors")
async def list_signal_vectors(
    _api_key: str = Depends(require_api_key),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    source_id: Optional[str] = None,
    dimension: Optional[str] = None,
    model: Optional[str] = None,
    created_after: Optional[str] = None,
    created_before: Optional[str] = None,
):
    """
    Paginated embedding metadata (no raw vector floats).

    Example: {"items": [{"embedding_id": "...", "dims": 384}], "total": 1}
    """
    _check_tier_vector()
    service = get_signal_service()
    return service.list_vectors(
        limit=limit,
        offset=offset,
        source_id=source_id,
        dimension=dimension,
        model=model,
        created_after=created_after,
        created_before=created_before,
    )


@router.get("/graph")
async def list_signal_graph(
    _api_key: str = Depends(require_api_key),
    dimension: Optional[str] = None,
    limit_nodes: int = Query(200, ge=1, le=1000),
    limit_edges: int = Query(500, ge=1, le=5000),
    edge_type: Optional[str] = None,
    min_weight: Optional[float] = None,
    source_id: Optional[str] = None,
):
    """Signal-layer graph nodes and edges."""
    _check_tier_graph()
    service = get_signal_service()
    return service.list_graph(
        dimension=dimension,
        limit_nodes=limit_nodes,
        limit_edges=limit_edges,
        edge_type=edge_type,
        min_weight=min_weight,
        source_id=source_id,
    )


@router.get("/dimensions")
async def list_signal_dimensions(_api_key: str = Depends(require_api_key)):
    service = get_signal_service()
    return service.list_dimensions()


@router.get("/data-health")
async def get_signal_data_health(_api_key: str = Depends(require_api_key)):
    service = get_signal_service()
    health = service.get_data_health()
    # Derived data that a failed job still owes. Surfaced on the health route
    # because "a batch silently lost its facts" is exactly the condition this
    # endpoint exists to catch, and it was invisible until now.
    try:
        from ..core.state import get_db_connection
        from ..enrichment.derivation_recovery import pending_derivation_summary

        if isinstance(health, dict):
            health["derivation_debt"] = pending_derivation_summary(get_db_connection())
    except Exception as exc:  # noqa: BLE001 — health must never 500
        logger.debug("derivation debt summary skipped: %s", exc)
    return health


@router.get("/derivation-debt")
async def get_derivation_debt(_api_key: str = Depends(require_api_key)):
    """Derivation jobs that failed and still owe their output."""
    from ..core.state import get_db_connection
    from ..enrichment.derivation_recovery import (
        list_pending_derivation_retries,
        pending_derivation_summary,
    )

    conn = get_db_connection()
    return {
        "summary": pending_derivation_summary(conn),
        "pending": list_pending_derivation_retries(conn, limit=200),
    }


@router.post("/derivation-debt/retry")
async def retry_derivation_debt(
    dry_run: bool = Query(default=False),
    source_id: Optional[str] = Query(default=None),
    limit: int = Query(default=20, ge=1, le=200),
    _api_key: str = Depends(require_api_key),
):
    """Re-run failed derivations. ``dry_run`` reports without writing."""
    from ..enrichment.derivation_recovery import retry_pending_derivations

    return await retry_pending_derivations(source_id=source_id, limit=limit, dry_run=dry_run)


@router.get("/topic-clusters")
async def list_topic_clusters(
    limit: int = Query(default=50, ge=1, le=200),
    dimension: Optional[str] = Query(default=None),
    _api_key: str = Depends(require_api_key),
):
    # Local API-key route: owner identity is established by the transport, so
    # the owner sees their own protected clusters here (same rule as the entity
    # registry above). The guard still exists so this route cannot drift into
    # serving a non-owner unfiltered.
    from ..features.lifecycle.blackhole_guard import owner_ui_guard
    from ..core.state import get_db_connection

    service = get_signal_service()
    return service.list_topic_clusters(
        guard=owner_ui_guard(get_db_connection()), limit=limit, dimension=dimension
    )


@router.get("/topic-clusters/{cluster_id}/members")
async def list_topic_cluster_members(
    cluster_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    _api_key: str = Depends(require_api_key),
):
    from ..features.lifecycle.blackhole_guard import owner_ui_guard
    from ..core.state import get_db_connection

    service = get_signal_service()
    try:
        return service.list_topic_cluster_members(
            cluster_id, guard=owner_ui_guard(get_db_connection()), limit=limit
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


class BriefUpdateBody(BaseModel):
    markdown_body: str = Field(..., min_length=0, max_length=50000)


class SignalObjectOverrideBody(BaseModel):
    payload: Dict[str, Any] = Field(default_factory=dict)


class FitEvaluateBody(BaseModel):
    opportunity_type: str = Field(..., min_length=1)
    context: Dict[str, Any] = Field(default_factory=dict)


@router.post("/fit/evaluate")
async def evaluate_fit(body: FitEvaluateBody, _api_key: str = Depends(require_api_key)):
    service = get_signal_service()
    try:
        return service.evaluate_fit(body.opportunity_type, context=body.context)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _entities_conn():
    from ..core.state import get_db_connection

    conn = get_db_connection()
    if conn is None:
        raise HTTPException(status_code=503, detail="database_unavailable")
    return conn


@router.get("/entities")
async def list_entities(
    q: Optional[str] = Query(default=None, max_length=200),
    entity_type: Optional[str] = Query(default=None, max_length=40),
    contacts_only: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _api_key: str = Depends(require_api_key),
):
    """Resolved entity registry (entity spine), sorted by mention count."""
    from ..features.entities.reads import list_entities as _list
    from ..features.lifecycle.blackhole_guard import owner_ui_guard

    conn = _entities_conn()
    return _list(
        conn,
        guard=owner_ui_guard(conn),
        q=q,
        entity_type=entity_type,
        contacts_only=contacts_only,
        limit=limit,
        offset=offset,
    )


# NB: must be declared before /entities/{entity_id} so "graph" isn't captured
# as an entity id.
@router.get("/entities/graph")
async def get_entity_graph(
    limit_nodes: int = Query(default=100, ge=1, le=5000),
    limit_edges: int = Query(default=300, ge=1, le=20000),
    min_weight: float = Query(default=0.0, ge=0.0),
    include_closed: bool = Query(default=False),
    as_of: Optional[str] = Query(default=None),
    selection: str = Query(default="weight"),
    offset: int = Query(default=0, ge=0),
    event_after: Optional[str] = Query(default=None),
    event_before: Optional[str] = Query(default=None),
    _api_key: str = Depends(require_api_key),
):
    """Entity-spine graph (decayed typed edges) in list_graph node/edge shape.

    Each edge carries valid_from/valid_to/last_event_at. ``as_of`` (ISO date)
    returns the graph as it stood at that instant (temporal scrubber);
    ``include_closed`` adds ended edges to the present view.
    ``event_after`` / ``event_before`` keep edges whose last activity falls
    in that range (playback loads a wide time window in one request).

    ``selection=weight`` (default) ranks by weight for MCP/minimal slices;
    ``selection=all`` ranks by recency for the owner knowledge-graph UI.
    """
    import asyncio

    from ..features.entities.reads import entity_graph
    from ..features.lifecycle.blackhole_guard import owner_ui_guard

    def _read():
        # Resolved on the worker, where it is used; the guard built from the
        # handle carries that handle, so it is built there too.
        conn = _entities_conn()
        return entity_graph(
            conn,
            guard=owner_ui_guard(conn),
            limit_nodes=limit_nodes,
            limit_edges=limit_edges,
            min_weight=min_weight,
            include_closed=include_closed,
            as_of=as_of,
            selection=selection,
            offset=offset,
            event_after=event_after,
            event_before=event_before,
        )

    return await asyncio.to_thread(_read)


@router.post("/entities/graph/rebuild")
async def rebuild_graph(
    reextract: bool = Query(default=False),
    _api_key: str = Depends(require_api_key),
):
    """Rebuild the entity graph from existing derived data (no NER re-run).

    Cheap and safe: recomputes co_occurrence + communicates_with edges from the
    resolved ``entity_mentions`` set, materializes facts + topic clusters from
    ``signal_objects`` into labeled temporal edges, recounts mentions, prunes
    orphans, and refreshes dossiers. Returns a before/after edge-count report
    (co_occurrence / communicates_with / topic_edges / fact_edges).

    Bounded by the current mentions + signal_objects; to grow the mention set
    (pick up entities from records never processed), re-run the ``entities``
    enrichment job via ``POST /enrichment/process`` with ``force_reprocess=true``.
    ``reextract`` is accepted for forward-compatibility.
    """
    import asyncio

    from ..features.entities.rebuild_subprocess import run_graph_rebuild
    from ..storage.db.write_gate import WriteGateDeferred

    _entities_conn()  # fail fast with 503 before spawning the worker

    def _rebuild():
        # run_graph_rebuild sends a file-backed rebuild to a SUBPROCESS: even
        # off the loop in to_thread, the in-process compute (goal embeddings,
        # role map, Louvain) monopolized the GIL and starved the event loop
        # for ~103s (2026-08-08). This worker thread only waits on the child.
        # It still uses its OWN thread-local connection for the in-memory
        # fallback, never the loop thread's.
        from ..core.state import close_thread_db_connection

        try:
            return run_graph_rebuild(_entities_conn())
        finally:
            # to_thread reuses pooled threads; don't leak a connection per run.
            close_thread_db_connection()

    try:
        return await asyncio.to_thread(_rebuild)
    except WriteGateDeferred as exc:
        # Another rebuild (timer- or endpoint-triggered) holds the advisory
        # lock; interleaving two full rebuilds helps nobody.
        raise HTTPException(status_code=409, detail=f"graph rebuild already running: {exc}")


@router.get("/entities/graph/search")
async def search_entity_graph(
    q: str = Query(..., min_length=1, max_length=500),
    limit_records: int = Query(default=40, ge=1, le=100),
    limit_entities: int = Query(default=30, ge=1, le=100),
    event_after: Optional[str] = Query(default=None),
    event_before: Optional[str] = Query(default=None),
    _api_key: str = Depends(require_api_key),
):
    """Semantic graph search: rank entities by hybrid vector+FTS evidence.

    Reuses the vectors search pipeline (query embed → ANN + FTS RRF over
    signal_embeddings) then joins the scored records onto graph entities via
    entity_mentions; materialized goal/topic/conversation nodes also match by
    label. ``event_after/before`` pair with the graph's time window. Returns
    {entities: [{entity_id, label, entity_type, score, evidence[]}], …}.
    """
    import asyncio

    from ..features.entities.graph_search import graph_search
    from ..features.signal.service import get_signal_service

    _check_tier_vector()
    service = get_signal_service()

    def _run():
        conn = _entities_conn()

        def search_fn(*, query, limit, event_after=None, event_before=None):
            return service.search_vectors(
                query=query,
                limit=limit,
                mode="hybrid",
                event_after=event_after,
                event_before=event_before,
            )

        return graph_search(
            conn,
            query=q,
            search_fn=search_fn,
            limit_records=limit_records,
            limit_entities=limit_entities,
            event_after=event_after,
            event_before=event_before,
        )

    return await asyncio.to_thread(_run)


@router.get("/entities/graph/activity")
async def entity_graph_activity_route(
    min_weight: float = Query(default=0.0, ge=0.0),
    since: Optional[str] = Query(default=None, max_length=40),
    until: Optional[str] = Query(default=None, max_length=40),
    _api_key: str = Depends(require_api_key),
):
    """Per-day edge-activity counts — the density strip under the graph scrubber.

    Returns ``{days: [{day: "YYYY-MM-DD", edges: N}], meta: {...}}``, one row per
    calendar day that saw activity, ordered oldest first. A day is an edge's
    ``last_event_at`` (UTC), never ``valid_from``: the scrubber's window filters
    on activity, so the bars have to be counting the same thing the window
    keeps, or the histogram would invite the owner to drag into a month whose
    height came from a rebuild's clock.

    Undated edges are excluded from the days and reported as
    ``meta.undated_edges`` — they are why the bars do not sum to the graph's
    edge count. ``min_weight`` mirrors the graph's own floor so raising it moves
    bars and edges together; ``since`` / ``until`` (ISO date or timestamp) bound
    the axis to the track the UI is drawing.

    These counts precede whatever the caller then hides: the graph read is
    page-capped, and the owner UI culls edge types, sources, roles and
    communities client-side. A day's number says activity exists there, not how
    many edges any particular view will draw.
    """
    import asyncio

    from ..features.entities.reads import entity_graph_activity
    from ..features.lifecycle.blackhole_guard import owner_ui_guard

    def _read():
        conn = _entities_conn()
        return entity_graph_activity(
            conn,
            guard=owner_ui_guard(conn),
            min_weight=min_weight,
            since=since,
            until=until,
        )

    return await asyncio.to_thread(_read)


@router.get("/entities/{entity_id}")
async def get_entity(
    entity_id: str,
    _api_key: str = Depends(require_api_key),
):
    """Entity detail: aliases, connections, recent mentions, dossier (owner view)."""
    from ..features.entities.reads import get_entity_detail
    from ..features.lifecycle.blackhole_guard import owner_ui_guard

    conn = _entities_conn()
    detail = get_entity_detail(conn, entity_id, guard=owner_ui_guard(conn))
    if detail is None:
        raise HTTPException(status_code=404, detail=f"entity not found: {entity_id}")
    return detail


@router.get("/entity-review")
async def list_entity_review(
    status: str = Query(default="pending", max_length=20),
    limit: int = Query(default=100, ge=1, le=500),
    _api_key: str = Depends(require_api_key),
):
    """Pending entity merge candidates (owner curation queue)."""
    from ..features.entities.consolidation import count_review, list_review

    conn = _entities_conn()
    items = list_review(conn, status=status, limit=limit)
    # ``total`` is the whole queue, not this page — counting ``items`` would
    # report the limit back as if it were the backlog.
    return {"items": items, "total": count_review(conn, status=status)}


@router.post("/entity-review/sweep")
async def run_entity_review_sweep(_api_key: str = Depends(require_api_key)):
    """Run the consolidation sweep now; returns proposal counts."""
    from ..features.entities.consolidation import propose_merges

    return propose_merges(_entities_conn())


@router.post("/entity-review/{review_id}/approve")
async def approve_entity_review(review_id: str, _api_key: str = Depends(require_api_key)):
    from ..features.entities.consolidation import resolve_review

    try:
        return resolve_review(_entities_conn(), review_id, action="approve")
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/entity-review/{review_id}/dismiss")
async def dismiss_entity_review(review_id: str, _api_key: str = Depends(require_api_key)):
    from ..features.entities.consolidation import resolve_review

    try:
        return resolve_review(_entities_conn(), review_id, action="dismiss")
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ---------------------------------------------------------------- affinity


class AffinityConfigBody(BaseModel):
    percentile: Optional[float] = Field(default=None, ge=90.0, le=99.9)
    nudge: Optional[str] = Field(default=None, pattern="^(fewer|more|ok)$")


class AffinityLabelBody(BaseModel):
    a: str = Field(..., min_length=1, max_length=80)
    b: str = Field(..., min_length=1, max_length=80)
    label: str = Field(..., pattern="^(useful|obvious|wrong|same_person)$")
    note: Optional[str] = Field(default=None, max_length=500)
    cosine: Optional[float] = Field(default=None, ge=0.0, le=1.0)


@router.get("/affinity/status")
async def get_affinity_status_api(_api_key: str = Depends(require_api_key)):
    """Last rebuild + current percentile + plain-language verdict."""
    from ..features.entities.affinity_owner import get_affinity_status

    return get_affinity_status(_entities_conn())


@router.put("/affinity/config")
async def put_affinity_config(
    body: AffinityConfigBody,
    _api_key: str = Depends(require_api_key),
):
    """Set P directly or nudge via too-few / looks-good / too-many."""
    from ..features.entities.affinity_owner import apply_affinity_config

    if body.percentile is None and body.nudge is None:
        raise HTTPException(
            status_code=400, detail="provide percentile or nudge (fewer|more|ok)"
        )
    return apply_affinity_config(
        _entities_conn(),
        percentile=body.percentile,
        nudge=body.nudge,  # type: ignore[arg-type]
    )


@router.post("/affinity/recompute")
async def post_affinity_recompute(_api_key: str = Depends(require_api_key)):
    """Rebuild context centroids then affinity edges now."""
    import asyncio

    from ..features.entities.affinity_owner import recompute_affinity_now

    return await asyncio.to_thread(lambda: recompute_affinity_now(_entities_conn()))


@router.get("/affinity/pairs")
async def list_affinity_pairs(
    limit: int = Query(default=50, ge=1, le=200),
    _api_key: str = Depends(require_api_key),
):
    """Active unlabeled affinity edges + suppressed near-misses for review."""
    from ..features.entities.affinity_owner import list_affinity_pairs_for_review

    return list_affinity_pairs_for_review(_entities_conn(), limit=limit)


@router.post("/affinity/pairs/label")
async def post_affinity_pair_label(
    body: AffinityLabelBody,
    _api_key: str = Depends(require_api_key),
):
    from ..features.entities.affinity_owner import label_affinity_pair

    try:
        return label_affinity_pair(
            _entities_conn(),
            entity_a=body.a,
            entity_b=body.b,
            label=body.label,
            note=body.note,
            cosine=body.cosine,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class EntitySplitBody(BaseModel):
    surface: str = Field(..., min_length=1, max_length=200)


@router.post("/entities/{entity_id}/split")
async def split_entity_surface(
    entity_id: str,
    body: EntitySplitBody,
    _api_key: str = Depends(require_api_key),
):
    """Owner unbind: split a surface's mentions out of this entity into a
    fresh one, with a permanent no-bind guard so the resolver never re-merges
    the pair (accidental-merge reversal; see consolidation.split_surface)."""
    import asyncio

    from ..core.state import close_thread_db_connection
    from ..features.entities.consolidation import split_surface

    _entities_conn()  # fail fast with 503 before spawning the worker
    surface = body.surface

    def _split():
        try:
            return split_surface(_entities_conn(), entity_id, surface)
        finally:
            close_thread_db_connection()

    try:
        return await asyncio.to_thread(_split)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class EntityMergeBody(BaseModel):
    absorb_entity_id: str = Field(..., min_length=1, max_length=80)
    # The owner's explicit "merge and keep Off-limits" (consolidation.merge_entity_pair). Absent or false: a merge of
    # an Off-limits entity with one that is not refuses (400), as before.
    keep_off_limits: StrictBool = False


@router.post("/entities/{entity_id}/merge")
async def merge_entity_into(
    entity_id: str,
    body: EntityMergeBody,
    _api_key: str = Depends(require_api_key),
):
    """Owner link: merge another entity into this one (drawer-driven inverse
    of split; see consolidation.merge_entity_pair)."""
    import asyncio

    from ..core.state import close_thread_db_connection
    from ..features.entities.consolidation import merge_entity_pair

    _entities_conn()  # fail fast with 503 before spawning the worker
    absorb_entity_id = body.absorb_entity_id
    keep_off_limits = body.keep_off_limits is True

    def _merge():
        try:
            return merge_entity_pair(_entities_conn(), entity_id, absorb_entity_id,
                                     keep_off_limits=keep_off_limits)
        finally:
            close_thread_db_connection()

    try:
        return await asyncio.to_thread(_merge)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/entities/{entity_id}/exclude")
async def exclude_entity_from_intelligence(
    entity_id: str,
    _api_key: str = Depends(require_api_key),
):
    """Owner exclusion: stop tracking this entity (tombstoned, reversible)."""
    from ..features.lifecycle.exclusions import ExclusionStore

    try:
        return ExclusionStore(_entities_conn()).exclude_entity(entity_ref=entity_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class EntityBlackholeBody(BaseModel):
    processing_tier: str = Field(default="secure", max_length=20)
    note: Optional[str] = Field(default=None, max_length=500)


@router.post("/entities/{entity_id}/blackhole")
async def blackhole_entity(
    entity_id: str,
    body: EntityBlackholeBody = EntityBlackholeBody(),
    _api_key: str = Depends(require_api_key),
):
    """Owner black hole: this entity is mine alone.

    Nothing is deleted — the owner keeps full visibility. Every other caller
    (third-party MCP agents, routines, grantees) is denied, and content
    mentioning it may only be processed by the tier's secure model set.
    Raises a rebuild-needed notification before the rebuild runs (D4).

    Marking an entry whose clean-up has not completed runs that clean-up: the
    retry of one that failed. Such a mark never loosens the entry's tier
    (`blackhole.start_waiting_clean_up`; review R1 node, R-B1).

    For an entry the upgrade carried and the owner has not acted on, this is
    the owner's act (third fix round, ruling P.3): it becomes a full entry and
    its clean-up runs. `entity_id` may be the entry's own id; an id of that
    shape that is no entry answers 404 and makes nothing (review R2-H3).
    """
    import asyncio

    from ..core.state import close_thread_db_connection
    from ..features.lifecycle.blackhole import BlackholeStore, start_waiting_clean_up
    from ..features.lifecycle.blackhole_rebuild import rebuild_for_blackhole

    _entities_conn()  # fail fast with 503 before spawning the worker
    processing_tier = body.processing_tier
    note = body.note

    def _blackhole():
        try:
            conn = _entities_conn()
            store = BlackholeStore(conn)
            result = start_waiting_clean_up(store, entity_id, processing_tier=processing_tier, note=note)
            if result is None:
                result = store.blackhole_entity(
                    entity_ref=entity_id,
                    processing_tier=processing_tier,
                    note=note,
                )
            # D4: the notification above was raised first, so the owner already
            # knows the hide is incomplete; now do the rebuild that makes it
            # true. Same worker / same connection — do not hop back to the loop
            # with a write-gate hold still possible.
            if not result.get("already_blackholed") or result.get("rebuild_state") != "complete":
                result["rebuild"] = rebuild_for_blackhole(conn, entity_id).as_dict()
            # The entry as the list shows it now, then what this call itself answers (as the relay handler does).
            from ..features.lifecycle.off_limits_list import describe

            record = store.get(str(result.get("blackhole_id") or entity_id))
            return {**(describe(conn, record) if record else {}),
                    **{key: result[key] for key in ("already_blackholed", "notification_id", "rebuild")
                       if key in result}}
        finally:
            close_thread_db_connection()

    try:
        return await asyncio.to_thread(_blackhole)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/entities/{entity_id}/blackhole")
async def unblackhole_entity(
    entity_id: str,
    _api_key: str = Depends(require_api_key),
):
    """Lift a black hole. Existing grants are not restored — normal permissions resume.

    `entity_id` may be the entry's own id: an entry with no linked entity, a
    handle only or an id only is removed that way (review R2-H3)."""
    import asyncio

    from ..core.state import close_thread_db_connection
    from ..features.lifecycle.blackhole import BlackholeStore

    _entities_conn()  # fail fast with 503 before spawning the worker

    def _unblackhole():
        try:
            return BlackholeStore(_entities_conn()).unblackhole_entity(entity_ref=entity_id)
        finally:
            close_thread_db_connection()

    return await asyncio.to_thread(_unblackhole)


@router.get("/blackholes")
async def list_blackholes(
    preview: Optional[str] = Query(default=None, max_length=40),
    _api_key: str = Depends(require_api_key),
):
    """The owner's off-limits list (mirrors the exclusions list in the drawer).

    Each row says whether the entry is carried and waiting, what to show it
    as, and its clean-up's state in true words. `preview=<an entry's own id>`
    adds what that entry's clean-up would withdraw, counted and not written
    (`off_limits_list.listing`)."""
    from ..features.lifecycle.off_limits_list import listing

    return listing(_entities_conn(), preview=preview)


class RecordBlackholeBody(BaseModel):
    canonical_table: str = Field(min_length=1, max_length=80)
    record_id: str = Field(min_length=1, max_length=500)
    note: Optional[str] = Field(default=None, max_length=500)


@router.post("/blackholes/records")
async def blackhole_record(body: RecordBlackholeBody):
    from ..features.lifecycle.record_protection import RecordProtectionStore

    try:
        return RecordProtectionStore(_entities_conn()).protect(**body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/blackholes/records/{record_id}")
async def unblackhole_record(record_id: str, canonical_table: str = Query(..., min_length=1, max_length=80)):
    from ..features.lifecycle.record_protection import RecordProtectionStore

    return {"removed": RecordProtectionStore(_entities_conn()).unprotect(canonical_table=canonical_table, record_id=record_id)}


@router.post("/blackholes/notifications/{notification_id}/dismiss")
async def dismiss_blackhole_notification(
    notification_id: str,
    _api_key: str = Depends(require_api_key),
):
    from ..features.lifecycle.blackhole import BlackholeStore

    return {"dismissed": BlackholeStore(_entities_conn()).dismiss_notification(notification_id)}


@router.get("/facts")
async def list_facts(
    predicate: Optional[str] = Query(default=None, max_length=80),
    dimension: Optional[str] = Query(default=None, max_length=40),
    pack: Optional[str] = Query(default=None, max_length=60),
    include_closed: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _api_key: str = Depends(require_api_key),
):
    """Atomic owner facts with temporal validity (belief history via include_closed)."""
    from ..features.facts.reads import list_facts as _list
    from ..features.lifecycle.blackhole_guard import owner_ui_guard

    conn = _entities_conn()
    return _list(
        conn,
        guard=owner_ui_guard(conn),
        predicate=predicate,
        dimension=dimension,
        pack=pack,
        include_closed=include_closed,
        limit=limit,
        offset=offset,
    )


@router.post("/facts/verdict")
async def post_fact_verdict(
    object_id: str = Body(...),
    action: str = Body(..., description="confirm | reject | edit"),
    object_value: Optional[str] = Body(default=None),
    asserted_by: Optional[str] = Body(default=None),
    note: Optional[str] = Body(default=None),
    _api_key: str = Depends(require_api_key),
):
    """Owner verdict on one fact: confirm (attest true), reject (close +
    tombstone this value), or edit (correct the value and/or attribution)."""
    from ..features.facts.verdicts import apply_fact_verdict

    try:
        return apply_fact_verdict(
            _entities_conn(),
            object_id=object_id,
            action=action,
            object_value=object_value,
            asserted_by=asserted_by,
            note=note,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/insights")
async def list_stat_insights(
    dimension: Optional[str] = Query(default=None, max_length=40),
    limit: int = Query(default=200, ge=1, le=500),
    _api_key: str = Depends(require_api_key),
):
    """Promoted statistical insights (owner-only rhythms, session stats, trends)."""
    from ..features.facts.reads import list_stat_insights as _list
    from ..features.lifecycle.blackhole_guard import owner_ui_guard

    conn = _entities_conn()
    return _list(conn, guard=owner_ui_guard(conn), dimension=dimension, limit=limit)


@router.get("/timeline")
async def list_timeline(
    canonical_table: Optional[str] = Query(default=None, max_length=60),
    source_id: Optional[str] = Query(default=None, max_length=120),
    actor_kind: Optional[str] = Query(default=None, pattern="^(human|ai|unknown)$"),
    date_from: Optional[str] = Query(default=None, max_length=32),
    date_to: Optional[str] = Query(default=None, max_length=32),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _api_key: str = Depends(require_api_key),
):
    """Unified temporal projection across canonical tables (newest first)."""
    from ..features.facts.reads import list_timeline as _list

    return _list(
        _entities_conn(),
        canonical_table=canonical_table,
        source_id=source_id,
        actor_kind=actor_kind,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        offset=offset,
    )


@router.get("/definitions")
async def list_signal_definitions(_api_key: str = Depends(require_api_key)):
    service = get_signal_service()
    return service.list_definitions()


@router.get("/definitions/{dimension}")
async def get_signal_definition(dimension: str, _api_key: str = Depends(require_api_key)):
    service = get_signal_service()
    try:
        return service.get_definition(dimension)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/objects")
async def list_signal_objects(
    dimension: str = Query(..., min_length=1),
    object_type: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    _api_key: str = Depends(require_api_key),
):
    service = get_signal_service()
    try:
        return service.list_signal_objects(dimension, object_type=object_type, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/objects/{object_id}")
async def get_signal_object(object_id: str, _api_key: str = Depends(require_api_key)):
    service = get_signal_service()
    try:
        return service.get_signal_object(object_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/objects/{object_id}/owner_override")
async def owner_override_signal_object(
    object_id: str,
    body: SignalObjectOverrideBody,
    _api_key: str = Depends(require_api_key),
):
    service = get_signal_service()
    try:
        return service.owner_override_signal_object(object_id, body.payload)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/briefs")
async def list_dimension_briefs(_api_key: str = Depends(require_api_key)):
    service = get_signal_service()
    return service.list_briefs()


@router.get("/briefs/{dimension}")
async def get_dimension_brief(dimension: str, _api_key: str = Depends(require_api_key)):
    service = get_signal_service()
    try:
        return service.get_brief(dimension)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.put("/briefs/{dimension}")
async def update_dimension_brief(
    dimension: str,
    body: BriefUpdateBody,
    _api_key: str = Depends(require_api_key),
):
    service = get_signal_service()
    try:
        return service.update_brief(dimension, body.markdown_body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/briefs/{dimension}/revisions")
async def list_dimension_brief_revisions(
    dimension: str,
    limit: int = Query(default=20, ge=1, le=100),
    _api_key: str = Depends(require_api_key),
):
    service = get_signal_service()
    try:
        return service.list_brief_revisions(dimension, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/briefs/{dimension}/refresh")
async def refresh_dimension_brief(
    dimension: str,
    limit: int = Query(default=40, ge=1, le=100),
    _api_key: str = Depends(require_api_key),
):
    service = get_signal_service()
    try:
        return await service.refresh_brief(dimension, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# --------------------------------------------------------------- timeline rollup

@router.get("/timeline/daily")
async def timeline_daily(
    _api_key: str = Depends(require_api_key),
    days: int = Query(90, ge=1, le=365),
):
    """Per-day lane counts + births + episodes (PLAN_TIMELINE_UNIFIED.md E1)."""
    from ..core.state import get_db_connection
    from ..features.timeline_rollup import timeline_daily_rollup

    conn = get_db_connection()
    if conn is None:
        raise HTTPException(status_code=503, detail="database unavailable")
    return timeline_daily_rollup(conn, days=days)


# --------------------------------------------------------------- attention triage

@router.get("/attention/dashboard")
async def attention_dashboard(
    _api_key: str = Depends(require_api_key),
    days: int = Query(14, ge=1, le=90),
    include_titles: bool = Query(True),
):
    """Data spine for the /data/attention tab (PLAN_ATTENTION_ANALYTICS_EXECUTION WS5.1)."""
    from ..core.state import get_db_connection
    from ..features.triage.dashboard import attention_dashboard_data

    conn = get_db_connection()
    if conn is None:
        raise HTTPException(status_code=503, detail="database unavailable")
    return attention_dashboard_data(conn, days=days, include_titles=include_titles)


# --------------------------------------------------------------- complexity

@router.get("/complexity/summary")
async def complexity_summary(
    _api_key: str = Depends(require_api_key),
    recompute: bool = Query(False),
    weeks: int = Query(12, ge=1, le=104),
    window_days: int = Query(30, ge=1, le=3650),
    half_life_days: Optional[float] = Query(None, ge=0.1, le=3650.0),
):
    """Data spine for the /data/complexity tab (PLAN_COMPLEXITY_DATA_PAGE.md).

    Snapshot computation is CPU-bound (~1s cold on a live-size DB), so it runs
    in a worker thread; warm calls serve the complexity_snapshots cache.
    """
    import asyncio

    from ..features.complexity.engine import get_complexity_summary

    return await asyncio.to_thread(
        lambda: get_complexity_summary(
            _entities_conn(),
            recompute=recompute,
            weeks=weeks,
            window_days=window_days,
            half_life_days=half_life_days,
        )
    )


@router.get("/complexity/timeline")
async def complexity_timeline(
    _api_key: str = Depends(require_api_key),
    recompute: bool = Query(False),
    weeks: int = Query(12, ge=1, le=104),
):
    import asyncio

    from ..features.complexity.engine import get_shift_timeline

    return await asyncio.to_thread(
        lambda: get_shift_timeline(_entities_conn(), recompute=recompute, weeks=weeks)
    )


@router.get("/complexity/topics/daily")
async def complexity_topics_daily(
    _api_key: str = Depends(require_api_key),
    days: int = Query(90, ge=1, le=365),
    top: int = Query(10, ge=1, le=24),
):
    """Per-day supertopic shares — the braid's substrate (PLAN_TIMELINE_UNIFIED.md E2)."""
    import asyncio

    from ..features.complexity.topics_daily import topics_daily

    return await asyncio.to_thread(lambda: topics_daily(_entities_conn(), days=days, top=top))


@router.get("/complexity/influence")
async def complexity_influence(
    _api_key: str = Depends(require_api_key),
    recompute: bool = Query(False),
    weeks: int = Query(12, ge=1, le=104),
    top_k: int = Query(5, ge=1, le=50),
    window_days: int = Query(90, ge=1, le=3650),
    target: Optional[str] = Query(None, max_length=500),
):
    import asyncio

    from ..features.complexity.engine import get_influence_threads

    return await asyncio.to_thread(
        lambda: get_influence_threads(
            _entities_conn(),
            recompute=recompute,
            weeks=weeks,
            top_k=top_k,
            window_days=window_days,
            target=target,
        )
    )


@router.get("/derivation/packs")
async def get_derivation_packs(time_zone: str = "UTC", _api_key: str = Depends(require_api_key)):
    """Lens catalog (W4.3): registry rows + live fact + quarantine counts."""
    from ..features.derivation.surfaces import list_packs

    return list_packs(_entities_conn(), time_zone=time_zone)


@router.put("/derivation/packs/{pack_id}")
async def put_derivation_pack(
    pack_id: str,
    enabled: bool = Body(..., embed=True),
    consent: bool = Body(False, embed=True),
    consent_note: str = Body("", embed=True),
    _api_key: str = Depends(require_api_key),
):
    """Enabling an outward pack (`net_subject: allow`) needs `consent: true`; without it
    the route answers 409 with the terms the owner must be shown.

    Only the owner socket, from a peer that may change things (the app, a confirmation the owner just gave on a
    terminal): over TCP the API key alone would switch a pack on or off with no person asked. The web app's switch
    travels as a relay message and is not this route."""
    from ..features.derivation.surfaces import ConsentRequired, set_pack_enabled
    from ..uds import OWNER_CONFIRMATION_MESSAGE

    if not _confirmed_owner_socket():
        return _backfill_refusal(403, "owner_confirmation_required", OWNER_CONFIRMATION_MESSAGE)
    try:
        ok = set_pack_enabled(_entities_conn(), pack_id, enabled,
                              consent=consent, consent_note=consent_note)
    except ConsentRequired as need:
        raise HTTPException(status_code=409, detail={"reason": "consent_required",
                                                     "terms": need.terms}) from need
    if not ok:
        raise HTTPException(status_code=404, detail=f"unknown pack {pack_id}")
    return {"pack_id": pack_id, "enabled": enabled, "consented": bool(consent and enabled)}


@router.get("/facts/conflicts")
async def get_fact_conflicts(
    limit: int = Query(default=100, ge=1, le=500),
    _api_key: str = Depends(require_api_key),
):
    """The A3 quarantine + Tier-2 conflict review queue (W4.2)."""
    from ..features.derivation.surfaces import list_conflicts

    return {"conflicts": list_conflicts(_entities_conn(), limit=limit)}


@router.post("/facts/conflicts/resolve")
async def post_fact_conflict_resolution(
    conflict_id: str = Body(...),
    status: str = Body(..., description="dismissed | accepted"),
    _api_key: str = Depends(require_api_key),
):
    from ..features.derivation.surfaces import resolve_conflict

    try:
        ok = resolve_conflict(_entities_conn(), conflict_id, status)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=404, detail=f"unknown conflict {conflict_id}")
    return {"conflict_id": conflict_id, "status": status}


@router.post("/derivation/offers/resolve")
async def post_pack_offer_resolution(
    offer_id: str = Body(...),
    action: str = Body(..., description="accept | dismiss"),
    _api_key: str = Depends(require_api_key),
):
    """Self-gating offers: the node offered, the owner decides (W-B)."""
    from ..features.derivation.surfaces import resolve_pack_offer

    try:
        out = resolve_pack_offer(_entities_conn(), offer_id, action)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not out:
        raise HTTPException(status_code=404, detail=f"unknown offer {offer_id}")
    return out


@router.post("/derivation/packs/{pack_id}/backfill")
async def post_pack_backfill(
    pack_id: str,
    limit: int = Body(200, embed=True, ge=1, le=1000),
    _api_key: str = Depends(require_api_key),
):
    """Bounded owner-initiated history backfill (lens catalog control): one batch, held open.

    Refused 409 `backfill_already_running` while a confirmed run is working through its packs
    (`backfill_runs`): a run and a single batch never share the local models. An automatic catch-up
    run is not a reason to refuse: it is asked to stop after the record in hand and this batch waits
    for it (`yield_to_owner`), on a worker thread.

    Only the owner socket, from a peer that may change things, as for a run's start: over TCP the API key alone
    would read history with no person asked."""
    import asyncio as _asyncio

    from ..features.derivation.backfill_runs import BackfillBusy, single_batch, yield_to_owner
    from ..features.derivation.surfaces import BackfillDeferred, run_pack_backfill
    from ..uds import OWNER_CONFIRMATION_MESSAGE

    if not _confirmed_owner_socket():
        return _backfill_refusal(403, "owner_confirmation_required", OWNER_CONFIRMATION_MESSAGE)

    try:
        await _asyncio.to_thread(yield_to_owner)
        with single_batch():
            stats = await _asyncio.to_thread(lambda: run_pack_backfill(_entities_conn(), pack_id, limit))
    except BackfillBusy as busy:
        raise HTTPException(status_code=409, detail={
            "error": busy.code, "message": "A backfill run is already working; wait for it or stop it."}) from busy
    except BackfillDeferred as deferred:
        # The owner picked Topos Facts and its weights cannot load: nothing was read or marked.
        raise HTTPException(status_code=503, detail={
            "error": deferred.code, "message": "The facts model that is picked could not load."}) from deferred
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"pack_id": pack_id, **stats}


# --- one confirmed backfill RUN (features/derivation/backfill_runs.py) -------------------------
# The owner's yes on a terminal (or the app) authorises a run: these packs, back to this date, this
# batch size, one batch each or until done. The node then works through it itself; the caller follows
# it by reading `runs/current`. Only the start is a change; the plan and the status are counts.


def _backfill_refusal(status: int, code: str, message: str):
    from fastapi.responses import JSONResponse

    return JSONResponse({"error": code, "message": message}, status_code=status,
                        headers={"Cache-Control": "no-store"})


def _confirmed_owner_socket() -> bool:
    """The request came over the owner socket from a peer that may change things: the app, the dev
    proxy on a node that allows it, or a confirmation the owner just gave on a terminal. The socket
    layer's gate already asked this for the route (`owner_door_routes`: dangerous); asking again here
    keeps a run's start closed over TCP, where that gate does not run, and with the split flag off."""
    from ..uds import current_socket_peer, current_transport, peer_may_change

    peer = current_socket_peer()
    return current_transport() == "uds" and peer is not None and peer_may_change(peer)


@router.get("/derivation/backfill/plan")
async def get_backfill_plan(
    pack_id: list[str] = Query(default=[]),
    since: Optional[str] = Query(default=None, max_length=10),
    _api_key: str = Depends(require_api_key),
):
    """What a backfill of these packs would do: records waiting per pack (dated `since` or later,
    when given), counted with each pack's own role gate and prefilter over the window a backfill
    walks, and the model that would read each pack. Counts and model names; nothing runs."""
    import asyncio as _asyncio

    from ..features.derivation import backfill_runs as runs

    asked = [str(p) for p in pack_id][:500]
    try:
        return await _asyncio.to_thread(lambda: runs.backfill_plan(_entities_conn(), asked, since))
    except runs.BackfillRefused as refused:
        return _backfill_refusal(400, refused.code, str(refused))


@router.post("/derivation/backfill/runs")
async def post_backfill_run(
    body: Dict[str, Any] = Body(...),
    _api_key: str = Depends(require_api_key),
):
    """Start the one backfill run: `{pack_ids: [...], limit: 1..1000, until_done: bool, since: "YYYY-MM-DD"|null}`.

    202 with the run's snapshot. 403 `owner_confirmation_required` unless the caller is the app or
    presents the owner's confirmation on the socket; 409 `backfill_already_running` while a run or a
    single batch is in flight; 404 `unknown_pack` / 409 `pack_not_enabled` / 400 for a plan that
    cannot run. Nothing in the body can widen a run that is already going."""
    import asyncio as _asyncio

    from ..features.derivation import backfill_runs as runs
    from ..uds import OWNER_CONFIRMATION_MESSAGE

    if not _confirmed_owner_socket():
        return _backfill_refusal(403, "owner_confirmation_required", OWNER_CONFIRMATION_MESSAGE)
    if not isinstance(body, dict) or set(body) - {"pack_ids", "limit", "until_done", "since"} \
            or not isinstance(body.get("until_done", False), bool):
        return _backfill_refusal(400, "backfill_plan_invalid", "body is {pack_ids, limit, until_done, since}")
    limit = body.get("limit", runs.DEFAULT_BATCH_LIMIT)
    try:
        since = runs.validate_since(body.get("since"))
        ordered = await _asyncio.to_thread(
            lambda: runs.validate_plan(_entities_conn(), body.get("pack_ids"), limit))
        run = runs.start_run(ordered, limit, bool(body.get("until_done", False)), since=since)
    except runs.BackfillRefused as refused:
        status = {"unknown_pack": 404, "pack_not_enabled": 409}.get(refused.code, 400)
        return _backfill_refusal(status, refused.code, str(refused))
    except runs.BackfillBusy as busy:
        return _backfill_refusal(409, busy.code, "A backfill is already running; follow it or stop it first.")
    from fastapi.responses import JSONResponse

    return JSONResponse({"run": run.snapshot()}, status_code=202, headers={"Cache-Control": "no-store"})


# --- the standing switch: keep the switched-on packs current (features/derivation/auto_catchup.py) ---
# Reading it is a read. Setting it is the owner's: it lets the node start runs by itself from then on.


@router.get("/derivation/backfill/auto")
async def get_backfill_auto(_api_key: str = Depends(require_api_key)):
    """The automatic catch-up: on or off, its two periods, how the last automatic look ended and when
    the next may start. State words, stamps and counts; nothing runs and no model is loaded."""
    import asyncio as _asyncio

    from ..features.derivation import auto_catchup as auto

    return await _asyncio.to_thread(lambda: auto.describe(_entities_conn()))


@router.put("/derivation/backfill/auto")
async def put_backfill_auto(
    body: Dict[str, Any] = Body(...),
    _api_key: str = Depends(require_api_key),
):
    """Turn the automatic catch-up on or off: `{enabled: bool, quiet_s?: int, min_gap_s?: int}`.

    403 `owner_confirmation_required` unless the caller is the app or presents the owner's confirmation
    on the socket, for off as for on: the setting is the owner's. 400 `auto_catchup_invalid` for a body
    that is not that. Answers the same body as the read."""
    import asyncio as _asyncio

    from ..features.derivation import auto_catchup as auto
    from ..uds import OWNER_CONFIRMATION_MESSAGE

    if not _confirmed_owner_socket():
        return _backfill_refusal(403, "owner_confirmation_required", OWNER_CONFIRMATION_MESSAGE)
    if not isinstance(body, dict) or set(body) - {"enabled", "quiet_s", "min_gap_s"} or "enabled" not in body:
        return _backfill_refusal(400, auto.AutoRefused.code, "body is {enabled, quiet_s, min_gap_s}")
    try:
        return await _asyncio.to_thread(lambda: auto.set_switch(
            _entities_conn(), body["enabled"], quiet_s=body.get("quiet_s"), min_gap_s=body.get("min_gap_s")))
    except auto.AutoRefused as refused:
        return _backfill_refusal(400, refused.code, str(refused))


# --- facts written from a reaction the owner sent (features/derivation/reaction_retract.py) ----------
# Counting them is a read. Ending them is the owner's: it changes what the node holds to be true.


@router.get("/derivation/reaction-facts")
async def get_reaction_facts(_api_key: str = Depends(require_api_key)):
    """The standing pack facts whose every source record is a reaction the owner sent in Messages:
    `{packs: [{pack_id, facts}], total, kept_confirmed, kept_marked, kept_other_record, kept_timing}`.
    Pack ids and counts; nothing is written."""
    import asyncio as _asyncio

    from ..features.derivation import reaction_retract as reactions

    return await _asyncio.to_thread(lambda: reactions.count(_entities_conn()))


@router.post("/derivation/reaction-facts/retract")
async def post_reaction_facts_retract(
    body: Dict[str, Any] = Body(...),
    _api_key: str = Depends(require_api_key),
):
    """End those facts: `{expected_total: N}`, the count the owner was shown.

    403 `owner_confirmation_required` unless the caller is the app or presents the owner's confirmation
    on the socket. 400 `reaction_facts_invalid` for a body that is not that. 409 `reaction_facts_changed`,
    with nothing written, when the count is no longer `expected_total`. Answers the count's shape plus
    `retracted` and `changed`: pack ids and counts, never a fact's value or a message's text."""
    import asyncio as _asyncio

    from ..features.derivation import reaction_retract as reactions
    from ..uds import OWNER_CONFIRMATION_MESSAGE

    if not _confirmed_owner_socket():
        return _backfill_refusal(403, "owner_confirmation_required", OWNER_CONFIRMATION_MESSAGE)
    expected = body.get("expected_total") if isinstance(body, dict) else None
    if not isinstance(body, dict) or set(body) != {"expected_total"} \
            or not isinstance(expected, int) or isinstance(expected, bool) or expected < 0:
        return _backfill_refusal(400, "reaction_facts_invalid", "body is {expected_total}")
    try:
        return await _asyncio.to_thread(
            lambda: reactions.retract(_entities_conn(), expected_total=expected))
    except reactions.RetractRefused as refused:
        return _backfill_refusal(409, refused.code, str(refused))


# --- a pack from a terminal: try a draft's own examples, switch a pack on or off -------------------------
# (features/derivation/pack_trial.py, surfaces.switch_pack). Neither is served over TCP: the trial is a model
# call the node's own admission must hold, and the switch is the owner's yes, which only the socket can carry.


def _on_owner_socket() -> bool:
    from ..uds import current_socket_peer, current_transport

    return current_transport() == "uds" and current_socket_peer() is not None


@router.get("/derivation/packs/try")
async def get_pack_trial_model(_api_key: str = Depends(require_api_key)):
    """Whether a trial could find its model: `{model, available: yes|no|unknown, max_examples}`. The model picked
    for facts and the model host's own list of what is on disk; no model is loaded or called, no host started."""
    import asyncio as _asyncio

    from ..features.derivation import pack_trial as trial

    status = await _asyncio.to_thread(lambda: trial.model_status(_entities_conn()))
    return {**status, "max_examples": trial.MAX_EXAMPLES}


@router.post("/derivation/packs/try")
async def post_pack_trial(
    body: Dict[str, Any] = Body(...),
    _api_key: str = Depends(require_api_key),
):
    """Run a pack file's own examples on the local model: `{content: "<the file's text>"}`.

    The examples are invented text in the file; no record of the owner's is read and nothing is written, so this
    needs no confirmation (`owner_door_routes`: open). It is the owner socket's only: 403 `owner_socket_only` over
    TCP. 400 `pack_trial_invalid` for a body that is not that, 400 `pack_invalid` for a file that is not a pack
    Topos can add, 400 `too_many_examples`, 409 `no_local_model`, 409 `trial_already_running`. Answers the report
    `pack_trial.run_trial` builds: per example the text, what was expected, what came back and pass or fail."""
    import asyncio as _asyncio

    from fastapi.responses import JSONResponse

    from ..features.derivation import pack_trial as trial

    if not _on_owner_socket():
        return _backfill_refusal(403, "owner_socket_only", "A pack is tried through the Topos on this computer.")
    content = body.get("content") if isinstance(body, dict) else None
    if not isinstance(body, dict) or set(body) != {"content"} or not isinstance(content, str):
        return _backfill_refusal(400, "pack_trial_invalid", "body is {content}")
    try:
        # A worker thread: a model call on the event loop's thread is not held by the node's admission.
        report = await _asyncio.to_thread(
            lambda: trial.run_trial(content.encode("utf-8", "surrogatepass"), _entities_conn()))
    except trial.TrialRefused as refused:
        status = 409 if refused.code in ("no_local_model", "trial_already_running") else 400
        return _backfill_refusal(status, refused.code, str(refused))
    return JSONResponse(report, headers={"Cache-Control": "no-store"})


@router.put("/derivation/packs/{pack_id}/switch")
async def put_pack_switch(
    pack_id: str,
    body: Dict[str, Any] = Body(...),
    _api_key: str = Depends(require_api_key),
):
    """Switch one pack on or off from a terminal: `{enabled: bool, definition?: "<digest>"}`.

    403 `owner_confirmation_required` unless the caller is the app or presents the owner's confirmation on the
    socket, for off as for on: the switch is the owner's, and off also takes the pack's facts away from the apps
    that read them. 400 `pack_switch_invalid` for a body that is not that. 404 `unknown_pack`. 409 `consent_in_app`
    for a pack that writes about other people (its consent stays in the app), 400 `definition_required` and 409
    `pack_changed` for a pack the owner added whose definition is not the one that was shown before the yes.
    Answers `{pack_id, enabled, changed}`."""
    import asyncio as _asyncio

    from ..features.derivation import surfaces
    from ..uds import OWNER_CONFIRMATION_MESSAGE

    if not _confirmed_owner_socket():
        return _backfill_refusal(403, "owner_confirmation_required", OWNER_CONFIRMATION_MESSAGE)
    definition = body.get("definition") if isinstance(body, dict) else None
    if not isinstance(body, dict) or set(body) - {"enabled", "definition"} or not isinstance(body.get("enabled"), bool) \
            or not (definition is None or (isinstance(definition, str) and 0 < len(definition) <= 128)):
        return _backfill_refusal(400, "pack_switch_invalid", "body is {enabled, definition}")
    try:
        return await _asyncio.to_thread(lambda: surfaces.switch_pack(
            _entities_conn(), pack_id, body["enabled"], definition=definition))
    except surfaces.PackSwitchRefused as refused:
        status = {"unknown_pack": 404, "definition_required": 400}.get(refused.code, 409)
        return _backfill_refusal(status, refused.code, str(refused))


@router.get("/derivation/backfill/runs/current")
async def get_backfill_run(_api_key: str = Depends(require_api_key)):
    """The active run, else the last one this node process finished, else `{"run": null}`.
    States, counts and seconds per batch (extraction and verification apart), the model that read and
    the model that checked each pack, and stamps; no record text or ids."""
    from ..features.derivation import backfill_runs as runs

    return {"run": runs.current()}


@router.post("/derivation/backfill/runs/current/stop")
async def post_backfill_run_stop(_api_key: str = Depends(require_api_key)):
    """Ask the active run to stop after the record in hand. Stopping starts nothing and unmarks
    nothing, so it needs no confirmation; a rerun resumes from `derivation_progress`."""
    from ..features.derivation import backfill_runs as runs

    stopping = runs.stop()
    return {"stopping": stopping is not None, "run": stopping or runs.current()}


@router.put("/entities/communities/{community_id}/name")
async def put_community_name_route(
    community_id: int,
    name: str = Body(..., embed=True),
    _api_key: str = Depends(require_api_key),
):
    """Owner rename for a graph community (stable-naming S3)."""
    from ..features.entities.community_names import core_fingerprint, rename_community
    from ..features.entities.community_naming import valid_label

    if not valid_label(name):
        raise HTTPException(status_code=400, detail="a short name (2-4 words, letters) required")
    conn = _entities_conn()
    rows = conn.execute(
        "SELECT entity_id, json_extract(metadata_json,'$.centrality.eigen')"
        " FROM entities WHERE json_extract(metadata_json,'$.community_id')=?",
        (community_id,),
    ).fetchall()
    if not rows:
        raise HTTPException(status_code=404, detail=f"unknown community {community_id}")
    ranked = [x[0] for x in sorted(rows, key=lambda x: -(x[1] or 0.0))]
    weights = {x[0]: float(x[1] or 0.0) for x in rows}
    from ..storage.db.write_gate import commit_connection, with_db_write
    with with_db_write():
        rename_community(conn, core_fingerprint(ranked, weights), name)
        conn.execute(
            "UPDATE entities SET metadata_json=json_patch(COALESCE(metadata_json,'{}'),"
            " json_object('community_label', ?))"
            " WHERE json_extract(metadata_json,'$.community_id')=?",
            (name, community_id),
        )
        commit_connection(conn)
    return {"community_id": community_id, "name": name, "members": len(rows)}


@router.get("/derivation/schema")
async def get_derivation_schema(_api_key: str = Depends(require_api_key)):
    """Per-predicate field schemas for the Fact Editor (W4.6)."""
    from ..features.derivation.surfaces import predicate_schemas

    return {"predicates": predicate_schemas(_entities_conn())}


@router.post("/facts/conflicts/promote")
async def post_conflict_promotion(
    conflict_id: str = Body(...),
    subject_entity_id: str = Body(""),
    new_person_name: str = Body(""),
    to_owner: bool = Body(False),
    value: Any = Body(None),
    _api_key: str = Depends(require_api_key),
):
    """Edit & add a quarantined extraction: the owner supplies the identity the
    machine refused to guess; ledgered as gold (W4.6)."""
    from ..features.derivation.surfaces import promote_conflict

    try:
        return promote_conflict(_entities_conn(), conflict_id,
                                subject_entity_id=subject_entity_id,
                                new_person_name=new_person_name,
                                value=value, to_owner=to_owner)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/facts/{object_id}/revise")
async def post_fact_revision(
    object_id: str,
    value: Any = Body(None),
    subject_entity_id: str = Body(""),
    evidence_date: str = Body(""),
    asserted_by: str = Body(""),
    _api_key: str = Depends(require_api_key),
):
    """Owner revision of a live pack fact: field/subject/date, never its kind (W4.6)."""
    from ..features.derivation.surfaces import revise_fact

    try:
        return revise_fact(_entities_conn(), object_id, value=value,
                           subject_entity_id=subject_entity_id,
                           evidence_date=evidence_date, asserted_by=asserted_by)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/facts/{object_id}/evidence")
async def get_fact_evidence_route(
    object_id: str,
    _api_key: str = Depends(require_api_key),
):
    """The records behind a fact — 'why does Topos believe this' (W4.7)."""
    from ..features.derivation.surfaces import fact_evidence

    try:
        return fact_evidence(_entities_conn(), object_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get('/calibration')
def calibration_pack():
    from ..features.calibration.store import catalog
    return catalog(_entities_conn())


@router.put('/calibration/answer')
def calibration_answer(body: dict = Body(...)):
    from ..features.calibration.store import save, RevisionConflict
    from ..permissions_v2.canonical import PolicyError
    try:
        return save(_entities_conn(), body)
    except RevisionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except (ValueError, PolicyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.post('/calibration/verify-claim')
def calibration_preview(body: dict = Body(...)):
    from ..features.calibration.store import verify
    from ..permissions_v2.truth_contract import TruthIntent
    from ..permissions_v2.canonical import PolicyError
    try:
        return verify(_entities_conn(), TruthIntent.parse(body))[0].model_dump()
    except PolicyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
