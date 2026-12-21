"""Control-plane message handling.

Handlers are registered per message type in domain modules; dispatch is a
registry lookup. Names are re-exported here for backwards compatibility
(tests monkeypatch e.g. topos.core.handlers.get_db_connection).
"""
from __future__ import annotations

from .common import (  # noqa: F401
    Any,
    Dict,
    HTTPException,
    List,
    MESSENGER_COMMUNITIES_TABLE,
    MESSENGER_PARTICIPANT_IMPORTANCE_TABLE,
    MESSENGER_SOCIAL_EDGES_TABLE,
    Optional,
    REGISTRY,
    RUNTIME_PROFILE_OPERATIONS,
    RawFileStore,
    ScopedTokenValidationError,
    UMAFilterError,
    _TABLE_ROW_CANONICAL_TIME_ORDER,
    _TABLE_ROW_TIME_ORDER_COLUMNS,
    _is_sqlite_conn,
    _normalize_contact_key,
    _resource_owner_for_mcp_log,
    _table_exists,
    _table_row_order_clause,
    _uma_transform_progress_hook,
    apply_filter_manifest,
    apply_filter_manifest_async,
    apply_message_contact_pipeline,
    asyncio,
    avg_message_length,
    base64,
    build_sql_constraints,
    compute_and_persist_messenger_analytics,
    connect_postgres,
    datetime,
    engine_state,
    enrich_contact_rows_with_resolved_display_names,
    enrich_conversation_thread_previews,
    ensure_messenger_analytics_tables,
    extract_field_transforms,
    extract_filter_manifest,
    get_db_connection,
    get_engine_config_value,
    get_limit_cap,
    get_mcp_request_counts,
    get_or_create_user_id,
    get_services,
    get_signal_identity,
    get_source_settings,
    get_uma_request_counts,
    get_user_id,
    hashlib,
    ingest_file_payload,
    ingest_ui_payload,
    json,
    layer_for_category,
    layer_kind_labels,
    load_raw_messages,
    logging,
    messages_by_sender,
    messages_per_day,
    os,
    put_signal_identity,
    put_source_settings,
    record_mcp_request,
    record_uma_request,
    resolve_file_format,
    resolve_participant_labels,
    resolve_runtime_profile,
    routine_uma_attribution,
    set_engine_config_value,
    settings,
    store_user_id,
    strip_contact_runtime_filters,
    time_module,
    timezone,
    total_messages,
    update_sync_result,
    uuid,
    validate_scoped_invocation_token,
)
from .config import (  # noqa: F401
    ALLOWED_PINNED_WIDGETS,
    MAX_PINNED_WIDGETS,
    UI_CONFIG_KEY,
    _default_ui_config,
    _normalize_ui_config,
)
from .device import (  # noqa: F401
    COMPUTE_ENVELOPE_SCHEMA_VERSION,
    _compute_envelope,
    _operation_to_msg_type,
)
from .messages import (  # noqa: F401
    _query_avg_message_length_db,
    _query_combined_avg_message_length,
    _query_combined_messages_by_sender,
    _query_combined_messages_per_day,
    _query_combined_total_messages,
    _query_messages_by_sender_db,
    _query_messages_per_day_db,
    _query_total_messages_db,
)
from .ingest import (  # noqa: F401
    _download_ingestion_payload,
    _owner_user_id_from_dataset_id,
)
from .database_explorer import (  # noqa: F401
    POOLED_DECLARED_ENDPOINT_POLICY,
    _POOLED_SCOPE_COLUMNS,
    _device_id_for_topos_key,
    _ensure_pooled_scope_journal_table,
    _pooled_endpoint_policy_for_message,
    _pooled_read_enforcement_enabled,
    _pooled_scope_backfill_apply,
    _pooled_scope_backfill_dry_run,
    _pooled_scope_backfill_rollback,
    _pooled_scope_columns_for_table,
    _pooled_scope_missing_predicate,
    _pooled_scope_tables,
    _pooled_table_scope_for_columns,
    _primary_dataset_id_for_engine_context,
    _resolve_table_row_order_clause,
    _safe_sql_identifier,
    _sqlite_query_plan,
)
from .messenger_analytics import (  # noqa: F401
    _build_messenger_contact_graph,
    _messenger_source_scope,
    _normalize_messenger_source_filter,
)
from .contacts_import import (  # noqa: F401
    _GOOGLE_CONTACT_IMPORT_SESSIONS,
    _resolve_contact_import_targets,
)
from .common import logger
from .registry import HANDLERS, OWNER_ONLY_MESSAGE_TYPES, handles  # noqa: F401
from . import (  # noqa: F401  (imported for handler registration side effects)
    aggregate,
    config,
    derivation,
    sources,
    filter_lab,
    enrichment_lab,
    home_chat,
    moments,
    routines,
    device,
    messages,
    ingest,
    signal_features,
    permissions_v2,
    permissions_v2_bind,
    permissions_v2_release,
    permissions_v2_ingestion,
    permissions_v2_identity,
    permissions_v2_owner,
    permissions_v2_away,
    query,
    database_explorer,
    enrichment,
    tool_index,
    messenger_analytics,
    mcp_clients,
    mcp_client_elevations,
    contacts_import,
    complexity,
    timeline_daily,
    graph_query,
    graph_summary,
    dashboard,
)


# --- Legacy inspection floor (22 Sep 2026 decision) ------------------------------
# These tools return unprojected substrate: rows (and the JSONL files behind them)
# or the names, shapes and counts of the owner's tables. Neither a disclosure
# tier nor a scope manifest is applied on their way out, so the only thing that
# bounds them is who may call them. Decided by the channel-verified class, never
# by a payload field (topos/principal.py):
#
# * OWNER_APP (the socket) is served.
# * THIRD_PARTY is refused unconditionally, on every channel and for every tool —
#   an enrolled tpk_ client on the local door, the shared key over TCP, and a
#   relay message the control plane stamped ``third_party``.
# * The control-plane relay deferral (CP_RELAY: the owner's hosted web app and
#   the sharing card's row counts), the routine lane (``owner_automation``) and
#   legacy no-principal mode are served — the control plane classified those
#   callers at its own door — but the owner's off-limits floor still applies to
#   them: once anything is black-holed, only the socket reads these tools,
#   because an owner MCP policy must not override the global floor.
#
# Before this the dispatcher had no gate on any of them (released 1.3.57), and
# the beta lineage's gate fired only once the owner had black-holed something —
# on for the careful owner, off for the new one.
LEGACY_INSPECTION_ROW_TYPES = frozenset(
    {"get_table_rows", "get_messages", "get_oplog", "get_analytics", "read_jsonl_file", "list_jsonl_files"}
)
LEGACY_INSPECTION_METADATA_TYPES = frozenset(
    {"list_database_tables", "get_table_schema", "get_table_count", "graph_summary"}
)
LEGACY_INSPECTION_TYPES = LEGACY_INSPECTION_ROW_TYPES | LEGACY_INSPECTION_METADATA_TYPES
#: Classes the control plane vouches for on the relay. Anything else that is not
#: the owner's own socket is a third party, whatever it calls itself.
_OWNER_SIDE_RELAY_CLASSES = frozenset({"cp_relay", "owner_automation"})
#: The inspection tools the control plane's routine bridge forwards under a routine's stamp
#: (`routines_engine_bridge`, read at befa2fcf: `_OWNER_TOOLS_SUMMARY`, `_OWNER_TOOLS_INFERENCE`,
#: `_OWNER_TOOLS_RAW`; its other tools are not inspection tools). For these, and for a verified
#: routine frame only, an Off-limits entry that is carried and waiting does not close the floor
#: below by itself (the fourth round): each row is filtered instead. A tool joins this list only
#: when the bridge sends it AND every row it answers with is filtered.
ROUTINE_BRIDGE_INSPECTION_TOOLS = frozenset(
    {"get_messages", "get_analytics", "list_database_tables", "get_table_rows", "get_oplog"}
)


def _legacy_inspection_refusal(message: Dict[str, Any], msg_type: str) -> Optional[Dict[str, Any]]:
    """The uniform 403 for a caller the floor refuses, or None to dispatch."""
    if msg_type not in LEGACY_INSPECTION_TYPES:
        return None
    from ...principal import OWNER_APP, current_principal

    cls = getattr(current_principal(), "cls", None)
    if cls == OWNER_APP:
        return None
    refusal = {"id": message.get("id"), "status": "error", "code": 403, "error": "owner_mode_required"}
    if cls is not None and cls not in _OWNER_SIDE_RELAY_CLASSES:
        return refusal
    from ...features.lifecycle.blackhole_guard import BlackholeGuard

    conn = get_db_connection()
    if conn is None:
        return refusal
    guard = BlackholeGuard(conn)
    if not guard.active:
        return None
    if msg_type in ROUTINE_BRIDGE_INSPECTION_TOOLS and _only_what_is_carried_closes_it(conn, guard):
        return None
    return refusal


def _refused_or_handled(handler: Any, message: Dict[str, Any], msg_type: str) -> "tuple[bool, Optional[Dict[str, Any]]]":
    """In a worker thread (NR166 R3b): the inspection floor's check, then the handler, both on this thread's own
    connection. ``(True, the refusal)`` or ``(False, the handler's response)``."""
    refusal = _legacy_inspection_refusal(message, msg_type)
    if refusal is not None:
        return True, refusal
    from .registry import run_whole

    return False, run_whole(handler, message)


def _only_what_is_carried_closes_it(conn: Any, guard: Any) -> bool:
    """Whether this is a routine's frame and the only thing that closes the inspection floor to it is an entry
    that is carried and waiting. Then the floor does not refuse: the owner's rule is that Off-limits hides the
    protected items and leaves the rest reachable, and a refused tool fails a routine's whole run. The rows are
    filtered instead, each one: by the share boundary's row veto in the row handlers, and by the lane's one filter
    on the way out (`_withhold_what_is_carried`), which refuses the frame if it cannot be built.

    False for every other caller, and whenever an entry the owner made or a record protection is there: the
    floor is then what it always was. False if the database cannot say."""
    from ...features.lifecycle.blackhole_guard import anything_is_carried
    from ...features.lifecycle.off_limits_view import is_routine_lane

    try:
        return (is_routine_lane() and anything_is_carried(conn)
                and not guard.active_apart_from_what_is_carried())
    except Exception:  # noqa: BLE001 -- what cannot be read closes the floor, as before
        return False


# --- A relay caller who is not this node's owner reaches only the share doors (review S4, H1) ---------------------
# The control plane stamps ``third_party`` on a frame it forwards for a caller who is not the owner's own
# application, and names that caller in the stamp. Until 1.5.0 the node had no rule of its own for such a frame
# outside the share doors: whether a recipient could reach ``query`` or a home chat session was decided by which
# frames the control plane happened to forward. Now a verified ``third_party`` stamp whose acting user is not this
# node's owner reaches only the types below, and every other type, handled or not, gets the refusal the dispatcher
# already gives a caller for a type it may not use.
#
# The list is what the control plane sends under such a stamp, each entry with the path that sends it. Its other
# ``third_party`` stamp, the MCP gateway's (``mcp_gateway.py`` ``_forward``), names the user the engine key is
# registered to, the owner, and is not this case. A capture app's write is stamped ``owner_app`` for the owner
# (``owner_write_stamp.stamp_app_ingest``), and another person's inbox write carries no stamp at all.
#
# All four are answered only at the socket's own gate (``control_plane_client._handle_message``), before this
# dispatcher; their handlers here refuse. They are listed so that the list is the whole of what a non-owner may
# send, and a share door's frame that does reach the dispatcher still gets its handler's own refusal.
NON_OWNER_RELAY_TYPES = frozenset({
    # A recipient's search of one share: permissions_v2/journey_conjunction.py (the app and the outside client),
    # routes/permissions_beta_source_read.py, and the batch route's one-by-one fallback (_relay_compat).
    "permissions_v2_message_search",
    # Several searches of one share in one frame: routes/permissions_beta_message_search_batch.py (_relay_native).
    "permissions_v2_message_search_batch",
    # A recipient's question to a share: journey_conjunction.py and routes/permissions_beta_source_read.py.
    "permissions_v2_answer_submit",
    # The answer to that question, fetched: the same two paths.
    "permissions_v2_answer_fetch",
})


# --- On a node that has sharing on, a frame that names another user is refused (review R1 node, R-H1 and R-M1) ------
# The rule above reads only a frame the control plane stamped ``third_party``. That left an ``owner_app`` stamp naming
# another user reaching every handled type, and an ``owner_automation`` stamp naming another user or a frame with no
# stamp at all reaching everything the relay deferral reaches. The owner's decision (7 Oct 2026): narrow it now, close
# it in 1.5.1, when the control plane stamps every frame it forwards. Both rules apply on a BOUND node only: there the
# owner's id was checked against the control plane's at the bind (``self_bind``), while an unbound node's own id can
# differ from the account's (``core/handlers/device.py`` keeps it), and comparing would turn the owner's own app away.
# Both only ever refuse.
#
# (a) A verified stamp of ANY class whose acting user is not the owner reaches only ``NON_OWNER_RELAY_TYPES``. A stamp
#     that names nobody is left as it is: the control plane stamps the routine lane's model call and query
#     ``owner_automation`` with no acting user (``routines_engine_bridge.py``).
# (b) A frame with NO stamp, or with a verified owner-side stamp that names nobody (re-check R2-L1), that names
#     another user in one of the identity fields the control plane forwards is refused the same way. The fields,
#     each as (where in the frame, key):
RELAY_IDENTITY_FIELDS = (
    ("caller", "requester_id"),            # mcp_gateway.py ``_caller_block``: who asked, on every gateway forward
    ("payload", "requester_id"),           # mcp_query.py ``prepare_engine_query_payload``: the same, for ``query``
    ("payload", "mcp_requester_id"),       # mcp_gateway.py ``_forward`` and routine_access_attribution.py
    ("payload", "user_id"),                # the signed-in caller on the owner's own routes (home chat, routines,
                                           # settings, sources), or the owner a write is for
    ("payload", "requesting_user_id"),     # who writes into an inbox (``app_ingest``)
)
#     A frame names another user when one of them holds a non-empty string that is not the owner's id. The control
#     plane sends two unstamped frames that name someone other than the owner on purpose (read at ``f30e4d1f``; every
#     other unstamped site names the signed-in caller its route requires to own the key, or the owner). Each is listed
#     with the fields that are not compared for it; None means the whole frame is not compared.
UNSTAMPED_NAMING_EXCEPTIONS: Dict[str, Optional[frozenset]] = {
    # Another person's write into the owner's inbox: ``requesting_user_id`` names the WRITER, and the control plane
    # stamps the frame only when the writer is the owner (routes/ingestion.py ``control_plane_app_ingest``,
    # usage_inbox_flush.py, owner_write_stamp.py ``stamp_app_ingest``). ``user_id``, the owner the write is for, is
    # still compared.
    "app_ingest": frozenset({("payload", "requesting_user_id")}),
    # The handshake (routes/engine_ws.py): it names the user the engine key is registered to. Its own handler
    # compares that with the node's id and keeps the node's (``device.handle_connection_info``).
    "connection_info": None,
}


def _owner_mode_refusal(message: Dict[str, Any]) -> Dict[str, Any]:
    """The dispatcher's one refusal for a type the caller may not use: the frame's id and nothing of the node."""
    return {"id": message.get("id"), "status": "error", "code": 403, "error": "owner_mode_required"}


# --- The owner's coding agent reaches three read types and nothing else (AI-tool on-ramp, CONTRACTS §1.2) --------
# An enrolled agent (Claude Code, Codex, Cursor, Gemini) on the owner socket is the class ``owner_agent``, minted by
# ``auth.py`` from its label and never equal to ``owner_app`` (lane L1; the constant lands in ``principal.py`` with
# that lane, so it is read here with a fallback to the literal). It is a POSITIVE list, not "everything that is not
# owner_only": ``delete_jsonl_file``, ``delete_source_install``, ``create_routine`` and ``ollama_install`` are not
# marked owner-only today and must still be closed to it (rev-1 security critic, finding 5). Checked first, before
# the signal and owner-only gates, so the agent hears one code for everything off its list.
from ... import principal as _principal_module  # noqa: E402

OWNER_AGENT = _principal_module.OWNER_AGENT
OWNER_AGENT_ALLOWED_TYPES = frozenset({"query", "aggregate", "get_sources"})


def owner_agent_allowed_types(principal: Any) -> frozenset:
    """The types an ``owner_agent`` may send: what an enrolled app's grant opens (``mcp_clients.AppGrant``, DR-66; its
    reads, and ``fact_feedback`` only when the owner gave it the feedback grant, DR-72), else the coding agents' three
    reads. Decided from the channel-verified principal, never from the payload."""
    from ...mcp_clients import app_agent_of, app_grant_of

    return app_grant_of(principal).message_types() if app_agent_of(principal) else OWNER_AGENT_ALLOWED_TYPES


def _app_query_in_bounds(principal: Any, payload: Any) -> bool:
    """An app's ``query`` names one of its granted scopes for a raw read, in the plain fields (DR-65, DR-66). A manifest
    can carry another scope, so an app's query has none. A coding agent's query is not narrowed here."""
    from ...mcp_clients import app_agent_of, app_grant_of

    if not app_agent_of(principal) or app_grant_of(principal).everything:   # an owner grant queries as a coding agent
        return True
    return isinstance(payload, dict) and not payload.get("manifest") and payload.get("access_mode") == "raw" \
        and payload.get("scope_id") in app_grant_of(principal).scopes


def _owner_agent_refusal(message: Dict[str, Any], msg_type: str) -> Optional[Dict[str, Any]]:
    """The refusal for an ``owner_agent`` on a type off its list, or None to go on. The owner-only gate's shape with
    its own code, so an agent's refusal is told from the owner's."""
    from ...principal import current_principal

    principal = current_principal()
    if getattr(principal, "cls", None) != OWNER_AGENT:
        return None
    if msg_type in owner_agent_allowed_types(principal) and (
            msg_type != "query" or _app_query_in_bounds(principal, message.get("payload"))):
        return None
    return {"id": message.get("id"), "status": "error", "code": 403, "error": "owner_agent_not_allowed"}


# --- Dangerous changes need the Topos app (CONTRACTS §1.6, PLAN §2.4; spike P0.11 said GO, mutations only) --------
# Any program running as the owner can open the 0600 socket, a tricked coding agent with a shell included. For the
# reads that is the owner's own data read by the owner's own process. For the changes below it is not: sharing and
# grant mutations, Off-limits edits, routines (they can mail other people), deletes, uninstall and scrub, model
# installs, truth seeding. On the REAL socket these take one of (``_dangerous_door_allowed``):
#
#   * a verified relay stamp — the web app through the control plane; a relay frame never arrives on the socket and
#     the relay's own rules decide it, unchanged;
#   * an attested app peer — the connected process is signed by a team named in ``TOPOS_OWNER_DOOR_TEAM_IDS``
#     (P4.1 for this subset only: nothing is refused at accept, uv's unsigned Python and curl keep the socket);
#   * the web app's dev proxy, when the node was started with ``TOPOS_DEV_PROXY_ALLOWED=1`` AND the request carries
#     ``x-topos-dev-proxy`` (a developer's own machine; neither alone opens anything);
#   * an owner-confirmation token — a CLI path asked the human on a TTY, wrote ``~/.topos/owner-confirm.token``
#     (0600, short-lived; ``uds.write_owner_confirmation``) and presents it in ``X-Topos-Owner-Confirm``; a token
#     serves one change.
#
# "The real socket" is decided at the socket layer, not by ``channel == "uds"`` on the principal: the node mints
# ``Principal(channel="uds")`` in-process in its own loops and routes, and nothing a principal says of itself is a
# socket. Only the socket server's ASGI wrapper sets a socket peer (``uds.current_socket_peer``); in-process callers
# have none and pass by construction.
#
# The set FAILS CLOSED (security review F1, 16 Oct 2026): the reads are named — ``OWNER_DOOR_READ_TYPES`` inside the
# owner_only / signal_* / permissions_v2_* families, ``OWNER_DOOR_OPEN_TYPES`` and the ``get_``/``list_`` shapes
# elsewhere, the recipient relay types — and EVERY other registered type is dangerous on the real socket, so a type
# registered tomorrow is dangerous the day it lands unless someone names it a read. The hand-enumerated
# ``OWNER_DOOR_MUTATIONS`` below is documentation of what P0.11 found and is asserted to be a subset. Enabling and
# syncing a bundled transcript source is the owner's own files read into his own node and is carved out
# (``_door_exempt``). The flag ``TOPOS_OWNER_DOOR_SPLIT`` is on by default (P0.11: the Mac app and the CLI never use
# the socket for a change; the only real socket callers of these doors are the dev proxy and
# ``scripts/permissions_v2/owner_entailment_review.py``, each with its leg above).
#: One flag and one message for both halves of the split: this one and the socket-layer gate for the HTTP routes
#: that never reach the dispatcher (``uds.owner_door_gate``, census in ``owner_door_routes``; spike P0.11b).
from ...owner_door_routes import TRANSCRIPT_SOURCE_IDS, transcript_install_body  # noqa: E402,F401
from ...uds import OWNER_CONFIRMATION_MESSAGE, OWNER_DOOR_SPLIT_ENV, owner_door_split_enabled  # noqa: E402,F401

#: Types the split never asks about, whatever the set says. Empty: the exemptions P0.11 found are legs, not types.
OWNER_DOOR_SPLIT_EXEMPT: frozenset = frozenset()
#: The doors the transcript carve-out applies to: ``source_sync`` by the payload's ``source_id``;
#: ``post_source_install`` by the definition it installs (``owner_door_routes.transcript_install_body``: the bundled
#: definition byte for byte, never a version row, never an edited copy — the install reads
#: ``source_definition_json.source_id``, not the top-level id). A patch of a transcript definition is a change to
#: it (its scope lists live there) and stays dangerous.
TRANSCRIPT_SOURCE_DOORS = frozenset({"source_sync", "post_source_install"})

#: Reads inside the owner_only, signal_* and permissions_v2_* families, each one named so it stays open on the
#: socket. A type that reads AND writes by an ``operation`` field (ownership, checking_model, entailment_review,
#: message_review, identity_command, affinity_config) is a mutation: the split is per type, not per payload.
OWNER_DOOR_READ_TYPES = frozenset({
    # Calibrate's catalog and private verification preview change no answer.
    # calibration_answer remains a dangerous mutation by subtraction.
    "calibration_catalog", "calibration_preview",
    # owner_only reads
    "get_dashboard_measurements",
    "get_database_explorer_summary", "pooled_scope_backfill_dry_run", "graph_cypher_query",
    "mcp_client_list", "mcp_client_list_elevations",
    "permissions_v2_status", "permissions_v2_share_catalog", "permissions_v2_share_counts",
    "permissions_v2_share_week", "permissions_v2_evidence_preview", "permissions_v2_evidence_review_read",
    "permissions_v2_evidence_review_queue", "permissions_v2_evidence_totals", "permissions_v2_projection_preview",
    "permissions_v2_projection_review_read",
    # Kept questions Wave 2: whether this node has caught up, counts from memory only; changes nothing.
    "get_sharing_readiness",
    # signal_* reads
    "signal_affinity_pairs", "signal_affinity_status", "signal_attention_dashboard", "signal_data_health",
    "signal_entity_graph", "signal_entity_graph_activity", "signal_entity_graph_search", "signal_evaluate_fit",
    "signal_get_brief", "signal_get_definition", "signal_get_entity", "signal_get_object",
    "signal_list_blackholes", "signal_list_brief_revisions", "signal_list_briefs", "signal_list_definitions",
    "signal_list_dimensions", "signal_list_entities", "signal_list_entity_review", "signal_list_facts",
    "signal_list_graph", "signal_list_insights", "signal_list_objects", "signal_list_timeline",
    "signal_list_topic_cluster_members", "signal_list_topic_clusters", "signal_list_vectors",
    "signal_search_vectors", "signal_timeline_daily", "signal_vector_source_text",
})
#: Reads outside the owner_only / signal_* / permissions_v2_* families that are not ``get_``/``list_`` by shape:
#: open on the socket. A name here is a promise that the handler changes nothing. Node-wide dials, imports,
#: installs, jobs, generation and planting doors are NOT here, whatever they are called (the security review's
#: list: put_*, store_message, app_ingest, consent_upgrade_step, start_ingestion, source_enrichment_*,
#: messenger_person_*, home_chat_memory, mcp_client_request_elevation, compute_invoke, llm_generation).
OWNER_DOOR_OPEN_TYPES = frozenset({
    "aggregate", "query", "query_live", "healthcheck",
    "blackhole_check_text", "blackhole_status",
    "complexity_influence", "complexity_summary", "complexity_timeline", "complexity_topics_daily",
    "describe_local_export", "graph_summary", "read_jsonl_file", "replay_projection_preview",
    "enrichment_catalog", "enrichment_coverage", "enrichment_preview", "enrichment_progress",
    "enrichment_status_source", "source_enrichments_list",
    "messenger_analytics_communities", "messenger_analytics_graph", "messenger_analytics_importance",
    "messenger_analytics_periods", "messenger_analytics_sources", "messenger_contact_graph",
    "messenger_curation_history", "messenger_directed_edges", "messenger_luck_surface", "messenger_naming_queue",
    "messenger_person_graph", "messenger_person_provenance", "messenger_relationship_signals",
    "messenger_relationships",
    "ollama_install_status", "ollama_list_models", "ollama_pull_status",
    "routine_has_active_run", "tools_index_status", "tools_retrieve", "scope_route", "truth_prompts",
    "verify_claim", "llm_cancel",
    # verify_claim v2: reads only; fixed node-written prompts (not an instruction sink); hosted model calls are
    # wallet-gated; owner class only at the truth door.
    "verify_claim_owner",
    # The inbound truth lane's two reads (owner class only at the truth door): counts per week, and the claim cards.
    # NOT here: truth_inbound_settings (it writes the lane's settings when its payload says set; a type that reads and
    # writes by a field is a change) and truth_claim_label (it writes the owner's label, the week's truth set, which
    # an agent must never edit). Both are dangerous on the socket by subtraction.
    "truth_weekly_stats", "truth_claim_cards",
    # An app's two reads (DR-61, DR-66): the facts of the packs its grant names, filtered for an agent, and the turns
    # around a message. Neither writes. The owner's app and an enrolled app only, decided in their handlers.
    "pack_facts", "reflection_facts", "message_context",
    # NOT here: fact_feedback (DR-72), the one write an app's grant can open. It stores the owner's reaction and rank,
    # so it is dangerous by subtraction; an enrolled app holding the grant passes by ``_app_granted_write``.
    # NOT here: tools_index rebuilds the tool index (INSERT OR REPLACE + DELETE with prune_missing,
    # features/signal/tool_index.py) — a write, and an instruction sink (security re-check N1).
})
#: Name shapes that are reads wherever they appear.
OWNER_DOOR_OPEN_PREFIXES = ("get_", "list_")
#: Mutations outside those families that P0.11 and the contract name (documentation: the set below is derived by
#: subtraction and this list is asserted to be inside it).
OWNER_DOOR_MUTATIONS = frozenset({
    # routines: they can mail other people (routines.py); a run executes one
    "create_routine", "patch_routine", "delete_routine", "delete_routine_runs", "create_routine_run",
    # model installs and pulls (device.py)
    "ollama_install", "ollama_pull_model",
    # deletes that are not owner_only (home_chat.py, filter_lab.py, database_explorer.py)
    "delete_home_chat_session", "delete_filter_lab_all_data", "delete_jsonl_file",
    # node-wide model configuration (config.py)
    "put_sanitization_ollama_config", "put_signal_extraction_config",
    # source install / patch / uninstall / scrub (sources.py; the HTTP twins are in api/source_install.py,
    # source_scrub.py and gated by the socket-layer census)
    "post_source_install", "patch_source_install", "delete_source_install", "post_source_scrub",
})


def owner_door_open_types() -> frozenset:
    """Every registered type that is open on the real socket: the named reads, the ``get_``/``list_`` shapes and
    the recipient relay types (decided by their stamp, never by a socket peer)."""
    from .registry import HANDLERS

    open_types = set(OWNER_DOOR_READ_TYPES) | set(OWNER_DOOR_OPEN_TYPES) | set(NON_OWNER_RELAY_TYPES)
    open_types |= {t for t in HANDLERS if t.startswith(OWNER_DOOR_OPEN_PREFIXES)}
    return frozenset(open_types & set(HANDLERS))


def _dangerous_types() -> frozenset:
    """The set, derived from the registry as it stands at import by SUBTRACTION: every registered type that is
    not an open read. Fail closed: a new type is dangerous until it is named a read."""
    from .registry import HANDLERS

    return frozenset(set(HANDLERS) - owner_door_open_types())


DANGEROUS_TYPES = _dangerous_types()


def _door_exempt(message: Dict[str, Any], msg_type: str) -> bool:
    if msg_type in OWNER_DOOR_SPLIT_EXEMPT:
        return True
    if msg_type not in TRANSCRIPT_SOURCE_DOORS:
        return False
    payload = message.get("payload") if isinstance(message.get("payload"), dict) else {}
    if msg_type == "post_source_install":
        return transcript_install_body(payload)
    return str(payload.get("source_id") or "").strip() in TRANSCRIPT_SOURCE_IDS


def _app_granted_write(principal: "Optional[object]", msg_type: str) -> bool:
    """Whether this is an enrolled app sending a write its own grant opens (``mcp_clients.AppGrant.write_types``:
    today ``fact_feedback`` alone, DR-72).

    The split asks for the human's yes before a change. For this change the yes was given on a terminal when the app
    was enrolled, to a question that named what the app may record, and the grant stored then is read from the app's
    row on every request (``auth.py``). So the grant is this door's confirmation, for that app and that type only.
    Read from the channel-verified principal and its stored grant, never from the frame; it does not lean on
    ``_owner_agent_refusal`` having run first. The type stays in ``DANGEROUS_TYPES``: every other socket caller,
    the owner's own unattested processes included, still needs one of the four legs.

    What this gives up: an app's label is a file the owner's other programs can read, so a program running as the
    owner that takes the label can record a reaction or a rank as that app. It can change nothing else: not a fact,
    not its text, and only on facts that app can already read."""
    from ...mcp_clients import app_agent_of, app_grant_of

    return bool(app_agent_of(principal)) and msg_type in app_grant_of(principal).write_types()


def _dangerous_door_allowed(principal: "Optional[object]", msg_type: str) -> bool:
    """Whether this request may pass a dangerous door: the four legs above, in order, and before them an enrolled
    app's own granted write (``_app_granted_write``). True for any request that is not on the real socket (a relay
    frame, an in-process principal, a TCP caller): those are decided by the gates that already exist, and nothing
    here widens them."""
    from ... import uds

    if getattr(principal, "channel", None) == "cp_relay":
        return True                                    # the relay stamp's own rules, unchanged
    if _app_granted_write(principal, msg_type):
        return True                                    # the yes at enrolment named this write (DR-72)
    peer = uds.current_socket_peer()
    if peer is None:
        return True                                    # not a socket request: in-process, or another channel
    # the owner's signed app; the developer's own web app on a node that allows it; or the human's yes on a TTY,
    # verified once where the peer was built (uds.socket_peer_from_scope) — the same legs as the socket-layer gate
    return uds.peer_may_change(peer)


def dangerous_door_refusal(message: Dict[str, Any], msg_type: str) -> Optional[Dict[str, Any]]:
    """The refusal for a dangerous change the socket peer may not make, or None to go on. Module-level so an HTTP
    route that calls a handler directly (not through the dispatcher) can ask the same question of its own type."""
    if msg_type not in DANGEROUS_TYPES or not owner_door_split_enabled() or _door_exempt(message, msg_type):
        return None
    from ...principal import current_principal

    if _dangerous_door_allowed(current_principal(), msg_type):
        return None
    return {"id": message.get("id"), "status": "error", "code": 403, "error": "owner_confirmation_required",
            "message": OWNER_CONFIRMATION_MESSAGE}


# --- The routine lane, and an Off-limits entry that is carried and waiting (the fourth round, 7 Oct 2026) ---------
# A routine's answers go to the owner and may be mailed to other people, and nothing on its frames says which. An
# entry the upgrade carried from an older "exclude" is therefore still withheld from a routine. It is withheld ITEM
# BY ITEM: it closes nothing by itself (the floors read the entries the owner made), and every answer the node gives
# on that lane passes the one filter below on its way out, whichever handler built it.
#
# What a routine can send, each with the stamp `owner_automation` (control plane `routines_engine_bridge`, read at
# befa2fcf: its scope query, its model call, and `forward_routine_tool` for the tools its access mode lists):
#
#   query                           the pipeline also applies the rule inside (`retrieval._carried_items`), so that
#                                   what it derives from the items is derived from what is left
#   get_messages, get_table_rows    rows. Not closed by a carried entry alone (`ROUTINE_BRIDGE_INSPECTION_TOOLS`);
#                                   each row passes the share boundary's own row veto in its handler, then this
#   get_analytics, list_database_tables, get_oplog
#                                   not closed by a carried entry alone; filtered here
#   get_sources_overview            answered as before; filtered here
#   get_database_explorer_summary   owner-only: refused to a routine whatever is Off-limits
#   llm_generation                  the routine's model call. Its answer is what a model wrote from a prompt the
#                                   control plane put together, not the owner's stored data read out, and the model
#                                   gate reads the owner's own view (`off_limits_view.for_own_processing`). Not
#                                   filtered here, exactly as before.
#
# Any other type a frame of that class names is filtered here too: the list above is what is sent, not what is
# covered.
ROUTINE_ANSWERS_NOT_READ_OUT = frozenset({"llm_generation"})


def _withhold_what_is_carried(message: Dict[str, Any], msg_type: str, response: Any) -> Any:
    """A routine's answer without anything that names a carried, waiting person; every other caller's answer, and
    a routine's while nothing is carried, exactly as the handler gave it.

    Decided by the channel-verified principal (`off_limits_view.is_routine_lane`), never by the frame. The items
    are found by `CarriedItems.withhold_from`: each element of each list in the answer, matched by the ids it
    carries and by the share boundary's own matcher. For the query architecture's envelope the answer is its
    `public_result`: the fields beside it are the turn's own bookkeeping. If the rule cannot be built while
    something is carried, the frame is refused: the answer is never sent unfiltered."""
    if msg_type in ROUTINE_ANSWERS_NOT_READ_OUT or not isinstance(response, dict):
        return response
    payload = response.get("payload")
    if not isinstance(payload, (dict, list)):
        return response
    from ...features.lifecycle.blackhole_guard import carried_items_for_routine
    from ...features.lifecycle.off_limits_view import is_routine_lane

    if not is_routine_lane():
        return response
    carried = None
    try:
        conn = get_db_connection()
        if conn is None:
            return _owner_mode_refusal(message)
        carried = carried_items_for_routine(conn)
        if carried is None:
            return response
        if isinstance(payload, dict) and "public_result" in payload:
            payload = {**payload, "public_result": carried.withhold_from(payload["public_result"])}
        else:
            payload = carried.withhold_from(payload)
    except Exception:  # noqa: BLE001 -- what cannot be filtered is not sent
        return _owner_mode_refusal(message)
    finally:
        if carried is not None:
            carried.close()
    return {**response, "payload": payload}


def _bound_owner_id() -> Optional[str]:
    """The owner the node's committed sharing config names, read from disk; None when it cannot be read.

    The file ``switches.is_bound`` just found to bind this node, where the heartbeat's key-id hint reads it
    (``self_bind.node_key_id_hint``): no lock, no runtime load, nothing written."""
    from pathlib import Path

    from ...permissions_v2 import switches
    from ...permissions_v2.runtime import NodeProtocolConfig, _private_file

    try:
        named = switches.explicit(switches.CONFIG_PATH)
        path = Path(named) if named is not None else switches.default_config_path()
        if path is None or not path.is_absolute():
            return None
        return NodeProtocolConfig.parse(_private_file(path.resolve(strict=True))).identity.owner_id
    except Exception:  # noqa: BLE001 -- unreadable is unknown, and unknown is never the owner
        return None


def _relay_owner_id() -> Optional[str]:
    """This node's owner: the bound identity's owner id, else ``engine_config.user_id``; None when the node cannot say.

    A bound node whose identity cannot be read answers None and never falls back to the engine config. Read-only:
    the engine config table is not created here when it is missing."""
    from ...permissions_v2 import switches

    try:
        if switches.is_bound():
            return _bound_owner_id() or None
        conn = get_db_connection()
        if conn is None:
            return None
        row = conn.execute("SELECT value FROM engine_config WHERE key = 'user_id'").fetchone()
    except Exception:  # noqa: BLE001 -- no database, no table, no row: the node cannot say
        return None
    value = row[0] if row else None
    return value if isinstance(value, str) and value.strip() else None


def _non_owner_relay_refusal(message: Dict[str, Any], principal: "Optional[object]") -> Optional[Dict[str, Any]]:
    """The refusal for a relay frame of a caller who is not this node's owner, or None to dispatch (H1; R-M1).

    Decided by the verified stamp alone. A ``third_party`` stamp whose acting user is not the owner, on every node:
    the owner is looked up for every such frame, whatever its type, so the work done does not depend on the type,
    and a node that cannot say who its owner is treats every third party as a non-owner. A stamp of an owner-side
    class (``owner_app``, ``owner_automation``) that names a user who is not the owner, on a bound node (rule (a)
    above); one that names nobody is the control plane's word that the frame is the owner's own and is not read."""
    from ...permissions_v2 import switches
    from ...principal import CP_RELAY, THIRD_PARTY

    cls = getattr(principal, "cls", None)
    if getattr(principal, "channel", None) != "cp_relay" or cls == CP_RELAY:   # not the relay's, or no stamp at all
        return None
    acting = getattr(principal, "acting_user", "") or ""
    if cls == THIRD_PARTY:
        owner = _relay_owner_id()
        if owner is not None and acting == owner:
            return None
    else:
        if not acting or not switches.is_bound():
            return None
        if acting == _bound_owner_id():           # None when the identity cannot be read: never the owner
            return None
    msg_type = str(message.get("type") or "").strip().lower()
    if msg_type in NON_OWNER_RELAY_TYPES:
        return None
    return _owner_mode_refusal(message)


def _unstamped_naming_refusal(message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The refusal for a frame with no stamp that names another user, on a bound node, or None to dispatch (rule (b)
    above). Reads only what the frame says of itself, which nothing verifies, and so can only refuse: a frame that
    names the owner or nobody is the relay deferral, as before. On a bound node whose identity cannot be read, a
    frame that names any user is refused."""
    from ...permissions_v2 import switches

    msg_type = str(message.get("type") or "").strip().lower()
    not_compared = UNSTAMPED_NAMING_EXCEPTIONS.get(msg_type, frozenset())
    if not_compared is None or msg_type in NON_OWNER_RELAY_TYPES:
        return None
    named = []
    for where, key in RELAY_IDENTITY_FIELDS:
        if (where, key) in not_compared:
            continue
        holder = message.get(where)
        value = holder.get(key) if isinstance(holder, dict) else None
        if isinstance(value, str) and value.strip():
            named.append(value)
    if not named or not switches.is_bound():
        return None
    owner = _bound_owner_id()
    if owner is not None and all(value == owner for value in named):
        return None
    return _owner_mode_refusal(message)


async def handle_control_plane_request(
    message: Dict[str, Any],
    principal: "Optional[object]" = None,
) -> Optional[Dict[str, Any]]:
    """Dispatch one control-plane message.

    `principal` is the CHANNEL-verified client class (topos/principal.py),
    supplied by the entry point that authenticated the caller — the HTTP routes
    pass what resolve_request_principal returned; the relay wrapper in app.py
    passes RELAY_PRINCIPAL. It is scoped onto a contextvar for the duration of
    the handler so the query pipeline's disclosure floors can read it without
    threading a parameter through every handler signature. It is never read
    from the message: a payload field claiming a principal is audit data at
    best and a spoof at worst.
    """
    from ...principal import reset_principal, set_principal

    msg_type = str(message.get("type") or "").strip().lower()
    handler = HANDLERS.get(msg_type)
    if handler is None:
        logger.warning("unhandled control plane message type: %r", msg_type)
        return {
            "id": message.get("id"),
            "status": "error",
            "error": f"unhandled message type: {msg_type}",
        }
    # User-facing / home-chat paths: log receipt so WS-forwarded work is visible in engine logs
    # (uvicorn.access only covers local HTTP, not control-plane WebSocket RPCs).
    if msg_type in {
        "llm_generation",
        "query",
        "query_live",
        "tools_retrieve",
        "upsert_home_chat_session",
        "delete_home_chat_session",
    }:
        logger.info("control plane request received type=%s id=%s", msg_type, message.get("id"))
    # None inherits the ambient principal (nested dispatch inside a handler must
    # not erase the channel's stamp); entry points always pass theirs explicitly.
    from ...principal import current_principal
    from .. import owner_requests

    token = set_principal(principal if principal is not None else current_principal())
    try:
        # The owner's request path (core/owner_requests.py): a frame of its types is counted pending while it is
        # handled, and its blocking steps take the owner executor instead of the default pool, so an index rebuild
        # or a derive storm holding that pool cannot queue the owner's screens. Any other type: unchanged.
        with owner_requests.owner_request(msg_type):
            return await _dispatch(message, msg_type, handler)
    finally:
        reset_principal(token)


async def _dispatch(message: Dict[str, Any], msg_type: str, handler: Any) -> Optional[Dict[str, Any]]:
    """``handle_control_plane_request``'s gates and the handler, with the principal set and the owner-request mark
    (when the type is one) in place."""
    from ...principal import current_principal
    from .. import owner_requests

    # The owner's coding agent: a positive list, checked before every other gate (CONTRACTS §1.2).
    refusal = _owner_agent_refusal(message, msg_type)
    if refusal is not None:
        return refusal
    # Signal APIs are the owner's inspection/curation surface, not a grant
    # transport. The HTTP dispatcher must not let a shared key sidestep the
    # owner-only proxy and invoke their unfiltered readers or mutations.
    if msg_type.startswith("signal_"):
        from ...principal import OWNER_APP

        if getattr(current_principal(), "cls", None) != OWNER_APP:
            return {"id": message.get("id"), "status": "error", "code": 403, "error": "owner_mode_required"}
    from .registry import OWNER_ONLY_MESSAGE_TYPES
    from ...principal import OWNER_APP

    if msg_type in OWNER_ONLY_MESSAGE_TYPES and getattr(current_principal(), "cls", None) != OWNER_APP:
        return {"id": message.get("id"), "status": "error", "code": 403, "error": "owner_mode_required"}
    # A dangerous change on the real owner socket needs the app, the web app, a confirmation or the dev
    # proxy (CONTRACTS §1.6). After the class gates, so their refusals and precedence are what they were.
    refusal = dangerous_door_refusal(message, msg_type)
    if refusal is not None:
        return refusal
    # The legacy inspection floor (fix/legacy-inspection-gate 33afaefd) replaces
    # the lineage's black-hole-conditional block: row tools refuse every
    # non-owner principal unconditionally, metadata tools refuse third parties.
    from .registry import OFF_LOOP_MESSAGE_TYPES

    if msg_type in OFF_LOOP_MESSAGE_TYPES:
        # NR166 R3b: this handler never awaits, so on the loop its queries would stall every other request.
        # It runs in a worker thread, on that thread's own connection, and the inspection floor's check
        # (an Off-limits read) goes with it. The principal set above goes with it too. An owner request's
        # worker is the owner executor's (core/owner_requests.py); any other's the default pool's, as before.
        refused, response = await owner_requests.run_off_loop(_refused_or_handled, handler, message, msg_type)
        if refused:
            return response
    else:
        refusal = _legacy_inspection_refusal(message, msg_type)
        if refusal is not None:
            return refusal
        response = await handler(message)
    from ...features.lifecycle.off_limits_view import is_routine_lane

    if is_routine_lane():
        # The routine lane's one filter on the way out. Off the event loop: it reads the database (a thread
        # gets its own connection, and the request's principal goes with the copied context).
        import asyncio

        response = await asyncio.to_thread(_withhold_what_is_carried, message, msg_type, response)
    return response


#: When the node last said in its log that a stamp did not verify, for each cause (``_note_unverified_stamp``).
_unverified_stamp_noted: Dict[str, float] = {}

#: The bind's ``cause`` (contract A2A-1, amendment 8) for a bind frame whose stamp did not verify, by the reason
#: ``relay_stamp.check_relay_stamp`` gives. A node code, never data.
STAMP_CAUSES = {"clock": "stamp_clock", "key": "stamp_key", "no_key": "stamp_key_unavailable"}
STAMP_CAUSE_OTHER = "stamp_invalid"
_BIND_TYPE = "permissions_v2_bind"


def _note_unverified_stamp(reason: str = "", offset: Optional[float] = None) -> None:
    """One log line a minute for each cause, naming no frame: after a control-plane key change, or on a computer
    whose clock is off, every stamped frame lands here. The line says which it is (review R1 node, R-M2)."""
    now = time_module.monotonic()
    noted = _unverified_stamp_noted.get(reason)
    if noted is not None and now - noted < 60.0:
        return
    _unverified_stamp_noted[reason] = now
    from ... import relay_stamp

    if reason == relay_stamp.NO_KEY:
        logger.warning("relay stamp not verified: this node has pinned no control-plane stamp key; "
                       "stamped frames are refused until it has one (it keeps trying to pin one)")
    elif reason == relay_stamp.WRONG_CLOCK:
        seconds = abs(int(offset or 0))
        logger.warning("relay stamp not verified: a clock is off. The stamp is signed by the pinned control-plane "
                       "stamp key, but by this node's clock it was issued %d s %s, and only %d s either side is "
                       "accepted: this node's clock is about %d s %s the control plane's. Stamped frames are "
                       "refused until this computer's clock is right",
                       seconds, "ago" if (offset or 0) >= 0 else "from now", relay_stamp.SKEW_S,
                       seconds, "ahead of" if (offset or 0) >= 0 else "behind")
    elif reason == relay_stamp.WRONG_KEY:
        logger.warning("relay stamp not verified: its signature does not verify under the pinned control-plane "
                       "stamp key (the control plane's key changed, this home pinned another control plane's key, "
                       "or the stamp was altered). Stamped frames are refused until the pinned key is the control "
                       "plane's: to pin it again, remove the pinned key file and restart")
    else:
        logger.warning("relay stamp not verified: it is not a stamp this node can read (malformed, a life over "
                       "the limit, or a class this node does not know); such frames are refused")


async def dispatch_relay_message(message: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The control-plane relay's entry point: stamp verification, the non-owner rule, then dispatch.

    A message carrying a VERIFIED Ed25519 stamp resolves to the CP's
    classification (topos/relay_stamp.py). A message with NO stamp keeps the
    CP_RELAY deferral, as before. A message whose stamp is there but does not
    verify is neither (review S4, M1): until 1.5.0 it was read as "no stamp",
    which is a more privileged class than a verified third party, so a frame the
    control plane had classified ``third_party`` gained the relay deferral by
    arriving late, under a rotated key or with a class this node does not know.
    It is now the least class there is, a third party that names nobody, which
    the non-owner rule refuses for every type but the share doors (and those
    refuse it themselves: they ask for a verified stamp). A stamp field of any
    value, null included, counts as a stamp. The log says why it did not verify
    (a clock, a key), and a bind frame's refusal says so in the bind's ``cause``
    (review R1 node, R-M2); no other type's refusal carries anything more.

    Module-level so the relay wiring in app.py and the tests exercise the same
    function.
    """
    from ...principal import RELAY_PRINCIPAL, THIRD_PARTY, Principal
    from ...relay_stamp import NO_STAMP, check_relay_stamp

    principal, reason, offset = check_relay_stamp(message)
    cause = None
    if principal is None:
        if reason != NO_STAMP:
            _note_unverified_stamp(reason, offset)
            principal = Principal(cls=THIRD_PARTY, channel="cp_relay")
            # Only the bind's answer has a ``cause`` (contract A2A-1, amendment 8); it says clock or key (R-M2).
            if str(message.get("type") or "").strip().lower() == _BIND_TYPE:
                cause = STAMP_CAUSES.get(reason, STAMP_CAUSE_OTHER)
        else:
            principal = RELAY_PRINCIPAL
            # No stamp at all: the deferral, unless on a bound node the frame names another user (R-H1, rule (b)).
            refusal = _unstamped_naming_refusal(message)
            if refusal is not None:
                return refusal
    elif principal.cls != THIRD_PARTY and not (principal.acting_user or ""):
        # A verified stamp of an owner-side class that names NOBODY (the routine lane's) is the control plane's word
        # that the frame is the owner's own, and rule (a) has nothing to compare. Its payload was read by neither
        # rule: such a stamp with a payload naming another user reached everything its class reaches (re-check
        # R2-L1). Rule (b) now reads it too, with the same fields and the same exceptions, on a bound node only.
        # The control plane sends two such stamps, both `owner_automation` (the routine's model call and its
        # scope query), and neither payload holds one of the five identity fields (read at cp befa2fcf).
        refusal = _unstamped_naming_refusal(message)
        if refusal is not None:
            return refusal
    refusal = _non_owner_relay_refusal(message, principal)
    if refusal is not None:
        return {**refusal, "cause": cause} if cause else refusal
    return await handle_control_plane_request(message, principal=principal)
