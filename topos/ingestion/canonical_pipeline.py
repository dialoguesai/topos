"""Shared canonical mapping and post-canonical signal/enrichment stages.

Signal dimensions are derived only from canonical table payloads — never from raw
retention or source flat tables.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Union

from ..ingestion.parsers.base import NormalizedRecord
from ..sources.definitions import CANONICAL_ADDRESS_BOOK_SOURCE_ID
from ..storage.db.write_gate import batched_writes, commit_connection, with_db_write

logger = logging.getLogger("topos.ingestion.canonical_pipeline")


def _bump_generation_after_canonicalize(db_conn, source_id: str, result: "CanonicalizeResult") -> None:
    if not db_conn or not source_id:
        return
    if not (
        result.canonical_records
        or result.messages_created
        or result.events_created
        or result.conversations_created
    ):
        return
    try:
        from ..query.source_generation import bump_source_generation

        bump_source_generation(db_conn, source_id)
    except Exception as exc:
        logger.debug("source generation bump skipped: %s", exc)


def _prepare_signal_record(record: Dict[str, Any]) -> Dict[str, Any]:
    from ..disclosure.coordinates import COORDINATE_COLUMNS
    from ..enrichment.jobs.canonical.brief_fallback import prepare_signal_record

    # A journal entry's position stays on its row (DISCLOSURE_RULES DR-77): the record handed to signal derivation
    # and enrichment (embeddings, entities, extraction, timeline) never carries it, so no derived layer can hold a
    # copy that would outlive the entry or reach a grantee.
    return prepare_signal_record({k: v for k, v in record.items() if k not in COORDINATE_COLUMNS})


_STALE_SEGMENT_DERIVED_TABLES = (
    ("entity_mentions", "record_id"),
    ("signal_embeddings", "record_id"),
    ("topic_cluster_members", "record_id"),
    ("cluster_candidates", "record_id"),
    ("timeline", "record_id"),
)


def _drop_derived_for_segment_ids(db_conn, stale_ids: Sequence[str]) -> None:
    """Remove derived rows for replaced caption fragments. No graph rebuild."""
    ids = [str(item) for item in stale_ids if str(item).strip()]
    if not ids or db_conn is None:
        return
    import sqlite3

    with batched_writes(db_conn):
        for start in range(0, len(ids), 400):
            chunk = ids[start : start + 400]
            placeholders = ",".join("?" * len(chunk))
            for table, column in _STALE_SEGMENT_DERIVED_TABLES:
                try:
                    db_conn.execute(
                        f"DELETE FROM {table} WHERE {column} IN ({placeholders})",
                        chunk,
                    )
                except sqlite3.OperationalError:
                    continue
        commit_connection(db_conn)


def _episode_role_mix(canonical_records: List[Dict[str, Any]]) -> Optional[str]:
    """Best-effort provenance-role histogram for the batch (P4.2).

    Uses the shared record_role contract (features/provenance/roles). The
    roles module lands in a parallel workstream — until it exists (or on any
    classification error) the mix stays NULL rather than guessing."""
    try:
        from ..features.provenance.roles import record_role
    except Exception:
        return None
    counts: Dict[str, int] = {}
    try:
        for rec in canonical_records:
            if not isinstance(rec, dict):
                continue
            table = str(rec.get("_table") or rec.get("canonical_table") or "")
            role = str(record_role(rec, table=table))
            counts[role] = counts.get(role, 0) + 1
    except Exception as exc:
        logger.debug("[PIPELINE:EPISODE] role mix skipped: %s", exc)
        return None
    return json.dumps(counts) if counts else None


def _record_episode(
    *,
    source_def,
    canonical_records: List[Dict[str, Any]],
    sync_batch_id: str,
    started_at: str,
    conn=None,
) -> Optional[str]:
    """B2.4 minimal episode object: one provenance row per canonical batch.

    Records how the system came to hold this batch (source, batch id, timing,
    record count; posture/role-mix best-effort and nullable — sibling
    workstreams fill them in). Never raises: episode bookkeeping must not be
    able to fail an ingest."""
    try:
        if conn is None:
            from ..core.state import get_db_connection

            conn = get_db_connection()
        if conn is None:
            return None
        posture = getattr(source_def, "posture", None)
        dataset_id = next(
            (
                str(rec["dataset_id"])
                for rec in canonical_records
                if isinstance(rec, dict) and rec.get("dataset_id")
            ),
            None,
        )
        episode_id = f"ep_{uuid.uuid4().hex[:16]}"
        role_mix_json = _episode_role_mix(canonical_records)
        with with_db_write():
            conn.execute(
                """
                INSERT INTO episodes (
                    episode_id, source_id, sync_batch_id, dataset_id,
                    started_at, finished_at, n_records, posture, role_mix_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    episode_id,
                    str(getattr(source_def, "source_id", "") or "") or None,
                    str(sync_batch_id or "") or None,
                    dataset_id,
                    started_at,
                    datetime.now(timezone.utc).isoformat(),
                    len(canonical_records),
                    str(posture) if posture else None,
                    role_mix_json,
                ),
            )
            commit_connection(conn)
        return episode_id
    except Exception as exc:
        logger.debug("[PIPELINE:EPISODE] episode record skipped: %s", exc)
        return None


@dataclass
class CanonicalizeResult:
    canonical_records: List[Dict[str, Any]] = field(default_factory=list)
    conversations_created: int = 0
    messages_created: int = 0
    events_created: int = 0
    timeline_rows_written: int = 0
    errors: List[Dict[str, Any]] = field(default_factory=list)
    #: message_id -> reason for writes the canonical store declined (a
    #: non-owner writer over an owner-written ai_chat or conversation row).
    refused: Dict[str, str] = field(default_factory=dict)
    #: Activity records a private (incognito) window produced: never written to a
    #: canonical table, never handed to derivation (see ``is_incognito_record``).
    withheld_incognito: int = 0


def parser_vouches_for_self_flag(source_def: Any, parser_cls: Any, writer_class: Optional[str] = None) -> bool:
    """Whether ``parser_cls``'s ``is_from_self`` may reach conversation staging.

    Only an engine-shipped parser, and only when someone the node trusts stands
    behind the flag: a source the owner uploads or the node syncs itself, or an
    app-pushed source written through an owner door (``writer_class`` is an owner
    class: the owner's own surface, or a capture app the control plane stamped
    as the owner's under rule C). A runtime parser's extract map can emit the key
    straight from raw JSON, and any other app-pushed payload is the app's
    say-so. An unknown delivery (stub definitions) carries nothing, and neither
    does a missing writer class: no door, no one vouching.
    """
    from ..features.provenance.writer_class import OWNER_WRITER_CLASSES
    from ..sources.definitions import DELIVERY_LOCAL_SYNC, DELIVERY_OWNER_UPLOAD
    from .parsers import BUNDLED_PARSER_CLASSES

    if not (isinstance(parser_cls, type) and parser_cls in BUNDLED_PARSER_CLASSES):
        return False
    if getattr(source_def, "delivery", None) in (DELIVERY_OWNER_UPLOAD, DELIVERY_LOCAL_SYNC):
        return True
    return writer_class in OWNER_WRITER_CLASSES


def build_staging_record(
    normalized_payload: Dict[str, Any],
    *,
    dataset_id: str,
    source_id: str,
    carry_self_flag: bool = False,
) -> Dict[str, Any]:
    staging: Dict[str, Any] = {
        "message_id": normalized_payload.get("message_id") or normalized_payload.get("id"),
        "dataset_id": dataset_id,
        "thread_id": normalized_payload.get("thread_id")
        or normalized_payload.get("conversation_id")
        or dataset_id,
        "ts": normalized_payload.get("ts")
        or normalized_payload.get("created_at")
        or normalized_payload.get("visited_at")
        or str(datetime.now(timezone.utc).timestamp()),
        "sender_type": normalized_payload.get("sender_type"),
        "content": normalized_payload.get("content"),
        "source_id": source_id,
    }
    if normalized_payload.get("sender_id") is not None:
        staging["sender_id"] = normalized_payload.get("sender_id")
    if "_metadata" in normalized_payload:
        staging["_metadata"] = normalized_payload["_metadata"]
    if normalized_payload.get("sender_is_name") is True:
        staging["sender_is_name"] = True
    # Where the conversation took place (parsers/voxterm_parser.py): for the conversations row only. The record
    # handed to derivation below is built field by field and never carries it (DISCLOSURE_RULES DR-77).
    place = normalized_payload.get("_conversation_place")
    if isinstance(place, dict):
        staging["_conversation_place"] = place
    if carry_self_flag:
        # Only a typed flag is the owner's: text such as "0" is truthy.
        # owner_user_id is never copied: a raw payload can hold a caller's claim
        # (run_signal_upload), and no lane reaching here attests the owner.
        staging["is_from_self"] = any(
            normalized_payload.get(key) is True
            or (type(normalized_payload.get(key)) is int and normalized_payload.get(key) == 1)
            for key in ("is_from_self", "from_self")
        )
    return staging


def activity_payload_to_signal_record(
    canonical_payload: Dict[str, Any],
    *,
    source_id: str,
) -> Dict[str, Any]:
    event_id = canonical_payload.get("event_id") or canonical_payload.get("record_id")
    return {
        "event_id": event_id,
        "record_id": event_id,
        "url": canonical_payload.get("url"),
        "title": canonical_payload.get("title"),
        # content/hostname/metadata_json are the activity row's SEMANTIC payload
        # (github commit messages, browser highlight spans, the declared-entity
        # mapping's metadata paths). Dropping them here made every activity row
        # embed as its title alone and left declared entity extraction reading
        # fields that were not in the record it was handed.
        "content": canonical_payload.get("content"),
        "hostname": canonical_payload.get("hostname"),
        "metadata_json": canonical_payload.get("metadata_json"),
        "activity_type": canonical_payload.get("activity_type"),
        "occurred_at": canonical_payload.get("occurred_at"),
        "source_id": source_id,
    }


#: The switch for the private-window withhold (OD-52 P1). On by default since October
#: 2026: an activity record flagged incognito gets no canonical row (see
#: :func:`is_incognito_record`). Off (``0``, ``false``, ``no`` or ``off``), it is written
#: like any other, as before.
#:
#: Why on by default: a private window is the browser's own way of saying "do not keep
#: this", and the plugin sees one only where its owner allowed it into private windows.
#: Nothing is destroyed: raw retention and the flat ``browser_visits`` row keep the visit
#: and its flag, as they did, so an owner who wants such visits searchable turns the switch
#: off and reprocesses. What it keeps them out of is everything built from canonical rows:
#: embeddings, topic clusters, entity mentions, the timeline and search. Browsing interests
#: never count a private visit either way (``permissions_v2/interest_family.py``, check 1).
INCOGNITO_WITHHOLD_FLAG = "TOPOS_ACTIVITY_INCOGNITO_WITHHOLD"
#: The keys a client names a private-window record by: the browser plugin sends
#: Chrome's ``tab.incognito``; the other two are the spellings a custom source uses.
_INCOGNITO_KEYS = ("incognito", "is_incognito", "isIncognito")
_INCOGNITO_TEXT = frozenset({"1", "true", "yes", "on"})
_SWITCH_OFF = frozenset({"0", "false", "no", "off"})


def incognito_withhold_enabled(env=None) -> bool:
    """On unless the switch says off: unset, blank and any other value keep the default."""
    env = os.environ if env is None else env
    return str(env.get(INCOGNITO_WITHHOLD_FLAG, "")).strip().lower() not in _SWITCH_OFF


def is_incognito_record(payload: Dict[str, Any]) -> bool:
    """Whether an activity record says it came from a private (incognito) window.

    A hard withhold at the canonical write (OD-52 P1): the flag used to be stored
    on the flat ``browser_visits`` row and read by nothing, while the visit itself
    became an activity row like any other. Any truthy spelling counts; a record
    that says nothing is not private.
    """
    for key in _INCOGNITO_KEYS:
        value = payload.get(key)
        if isinstance(value, bool):
            if value:
                return True
        elif isinstance(value, (int, float)):
            if value != 0:
                return True
        elif isinstance(value, str) and value.strip().lower() in _INCOGNITO_TEXT:
            return True
    return False


def _declined(result: "CanonicalizeResult", ref: Any, table: str) -> bool:
    """Record a write the canonical store refused; True when it was refused.

    A refused row is left as it was and its record is not handed to derivation:
    deriving from the declined values under the row's id would attach them to
    the owner's row.
    """
    reason = getattr(ref, "refused", None)
    if not reason:
        return False
    from ..storage.canonical.canonical_store import REFUSED_OWNER_ROW_REWRITE

    result.refused[str(ref.record_id)] = reason
    if reason == REFUSED_OWNER_ROW_REWRITE:
        result.errors.append({"error": "owner_row_rewrite_refused", "table": table, "record_id": ref.record_id})
    return True


def canonicalize_normalized_batch(
    db_conn,
    source_def,
    normalized_records: Sequence[Union[NormalizedRecord, Dict[str, Any]]],
    *,
    dataset_id: str,
    sync_batch_id: str,
    parser_cls: Any = None,
    writer_class: Optional[str] = None,
    writer_app_id: Optional[str] = None,
    writer_dataset_id: Optional[str] = None,
) -> CanonicalizeResult:
    """Map normalized ingest records into canonical tables; return signal-ready dicts.

    ``parser_cls`` is the parser that produced ``normalized_records``; see
    :func:`parser_vouches_for_self_flag`. ``None`` carries no ``is_from_self``.

    ``writer_class`` is the door that wrote the batch
    (``features/provenance/writer_class.py``). It is stamped on every record
    handed to derivation, where it caps the role gate, and recorded on the rows
    of ``conversation_messages`` and of every table in ``WRITER_CLASS_TABLES``.
    None = an internal path with no door: records written through the canonical
    store take the class the stored row already has.

    ``writer_app_id`` is the owner's capture app behind an ``owner_app`` relay
    write (``writer_class.writer_app_for_principal``). ``ai_chat_messages`` and
    the ``WRITER_CLASS_TABLES`` families (journal, profile, documents, calendar,
    financial, location) record it: it is what lets a capture row prove its
    origin (``permissions_v2/ai_chat_capture.py``, ``capture_receipts.py``).

    ``dataset_id`` is the dataset the door wrote the batch into. When a door
    wrote it (``writer_class`` set), those same tables record it as
    ``writer_dataset_id``, never a record's own dataset field: none of them has
    a dataset otherwise, and RD5 resolves a row's source posture from this one.

    ``writer_dataset_id`` is the name the door gives that dataset when it is not
    ``dataset_id``'s: the ``app_ingest`` door names the source's install for a
    journal or activity write (``permissions_v2/capture_receipts.door_dataset``),
    the dataset such a row is proven against. It applies to the tables recorded
    beside the door's class below (journal, profile, documents, calendar,
    financial, location, activity) and to AI chat; the file-import door names
    the install for a journal, activity or AI-chat export import
    (``ingestion/manager._install_door_dataset``). Ignored without a class,
    like the app.
    """
    # What a door records beside its class. Both follow the class: no class, no app, no dataset.
    door_identity = {
        "writer_app_id": writer_app_id if writer_class is not None else None,
        "writer_dataset_id": (writer_dataset_id or dataset_id) if writer_class is not None else None,
    }
    if not db_conn or not source_def or not normalized_records:
        return CanonicalizeResult()

    source_id = source_def.source_id
    group = getattr(source_def, "canonical_group_id", None)
    result = CanonicalizeResult()

    def _finish() -> CanonicalizeResult:
        # Every record handed to derivation carries the door that wrote its
        # batch; branches that know a row's stored class stamp it themselves.
        for rec in result.canonical_records:
            if isinstance(rec, dict) and "writer_class" not in rec:
                rec["writer_class"] = writer_class
        if result.canonical_records:
            from ..features.timeline_projection import project_timeline_rows
            from ..storage.share_excluded import record_share_excluded

            # A row the owner keeps from every share (CONTRACTS §2.6) gets no timeline projection: the flag
            # travels in the record's own metadata, read here before anything downstream sees the row.
            projectable = [rec for rec in result.canonical_records if not record_share_excluded(rec)]
            if projectable:
                projection = project_timeline_rows(db_conn, projectable)
                result.timeline_rows_written = projection.written
        _bump_generation_after_canonicalize(db_conn, source_id, result)
        return result

    payloads: List[Dict[str, Any]] = []
    for item in normalized_records:
        if isinstance(item, NormalizedRecord):
            payloads.append(dict(item.payload))
        elif isinstance(item, dict):
            payloads.append(dict(item))
        else:
            continue

    carry_self_flag = parser_vouches_for_self_flag(source_def, parser_cls, writer_class)
    staging_records = [
        build_staging_record(payload, dataset_id=dataset_id, source_id=source_id, carry_self_flag=carry_self_flag)
        for payload in payloads
    ]

    if group == "conversations":
        try:
            from ..storage.canonical import ConversationsTablesManager

            conv_result = ConversationsTablesManager(db_conn).upsert_message_batch(
                staging_records,
                dataset_id,
                source_id,
                sync_batch_id=sync_batch_id,
                writer_class=writer_class,
                refused=result.refused,
            )
            result.conversations_created = int(conv_result.get("conversations_created", 0))
            result.messages_created = int(conv_result.get("messages_created", 0))
            for staging in staging_records:
                if str(staging.get("message_id") or "") in result.refused:
                    # The stored row is unchanged; deriving from the declined
                    # text under its message id would attach it to that row.
                    continue
                metadata_json = None
                if "_metadata" in staging:
                    metadata_json = json.dumps(staging["_metadata"])
                result.canonical_records.append(
                    {
                        "message_id": staging.get("message_id"),
                        "conversation_id": staging.get("thread_id")
                        or staging.get("conversation_id")
                        or dataset_id,
                        "sender_type": staging.get("sender_type"),
                        "sender_id": None,
                        # Carry the parser-validated flag, as in the stored row.
                        "is_from_self": staging.get("is_from_self") is True,
                        "ts": staging.get("ts"),
                        "content": staging.get("content"),
                        "content_rendered": None,
                        "metadata_json": metadata_json,
                        "seq": 0,
                        "source_id": source_id,
                        "writer_class": writer_class,
                        # Table stamp: without it these records are
                        # key-for-key identical to ai_chat records (both say
                        # sender_type='human'), so downstream attribution
                        # (stats tabling, fact-extraction owner gate) cannot
                        # tell the families apart.
                        "_table": "conversation_messages",
                    }
                )
        except Exception as exc:
            logger.error("[PIPELINE:CANONICAL] conversations upsert failed: %s", exc, exc_info=True)
            result.errors.append({"step": "conversations", "error": str(exc)})
        return _finish()

    if group == "activity":
        try:
            from ..canonicalization.declared_field_map import build_canonical_mapper
            from ..storage.canonical.activity_tables import ActivityEventsManager

            # Code mapper, declared field map (§5a), or both — see
            # canonicalization/declared_field_map.py. browser_activity stays the
            # fallback for sources that declare neither.
            mapper = build_canonical_mapper(
                source_def,
                default_table="activity_events",
                fallback_mapper_id="browser_activity",
            )
            # Dual-lane sources (github_activity) emit rows for more than one
            # canonical table from a single event via map_many(); each record
            # carries an explicit target table (None → the group's default,
            # activity_events). Group by table and route each group through
            # the right upsert path.
            payloads_by_table: Dict[str, List[Dict[str, Any]]] = {}
            withhold_incognito = incognito_withhold_enabled()
            for payload in payloads:
                if withhold_incognito and is_incognito_record(payload):
                    # Withheld before the mapper, which drops the flag: no row in any
                    # canonical table, nothing for derivation, the timeline or an index.
                    result.withheld_incognito += 1
                    continue
                norm = NormalizedRecord(
                    record_id=str(payload.get("id") or payload.get("record_id") or payload.get("message_id")),
                    payload=payload,
                )
                if mapper:
                    for mapped in mapper.map_many(norm):
                        table = mapped.table or "activity_events"
                        # Declared field maps must not strip capture provenance.
                        from ..features.provenance.browser_actor import BROWSER_SOURCES, browser_actor, _object
                        if table == "activity_events" and source_id in BROWSER_SOURCES:
                            meta = _object(mapped.payload.get("metadata_json"))
                            mapped.payload["metadata_json"] = {**meta, "browser_actor": browser_actor(payload)}
                        payloads_by_table.setdefault(table, []).append(mapped.payload)
            if result.withheld_incognito:
                logger.info(
                    "[PIPELINE:CANONICAL] withheld %d private-window record(s) for source %s",
                    result.withheld_incognito,
                    source_id,
                )
            mapped_payloads = payloads_by_table.get("activity_events", [])
            if mapped_payloads:
                batch_result = ActivityEventsManager(db_conn).upsert_batch(
                    mapped_payloads,
                    source_id=source_id,
                    sync_batch_id=sync_batch_id,
                    writer_class=writer_class,
                    writer_app_id=writer_app_id,
                    # The install's dataset when the door named it (app_ingest), else dataset_id.
                    writer_dataset_id=door_identity["writer_dataset_id"],
                )
                result.events_created = int(batch_result.get("events_created", 0))
                for canonical_payload, ref in zip(mapped_payloads, batch_result["refs"]):
                    if _declined(result, ref, "activity_events"):
                        # The mapper prefixes the canonical id ("browser:<record>"), and the
                        # raw row a batch import retains is keyed by the source record: name
                        # the refusal by both, or the raw undo misses it and a reprocess from
                        # raw (which the store does not gate) replays the refused write.
                        source_record_id = str(canonical_payload.get("source_record_id") or "")
                        if source_record_id:
                            result.refused.setdefault(source_record_id, result.refused[str(ref.record_id)])
                        continue
                    stored_meta = db_conn.execute("SELECT metadata_json FROM activity_events WHERE event_id=?", (ref.record_id,)).fetchone()
                    if stored_meta is not None:
                        canonical_payload["metadata_json"] = stored_meta[0]
                    signal_record = _prepare_signal_record(
                        activity_payload_to_signal_record(canonical_payload, source_id=source_id)
                    )
                    # Table stamp: a dual-lane batch mixes canonical families,
                    # so downstream attribution cannot rely on the group-level
                    # default stamp alone.
                    signal_record["_table"] = "activity_events"
                    if ref.writer_class is not None:
                        # The row's class (a replay keeps it); otherwise _finish stamps the door's.
                        signal_record["writer_class"] = ref.writer_class
                    result.canonical_records.append(signal_record)
            for extra_table, extra_payloads in payloads_by_table.items():
                if extra_table == "activity_events" or not extra_payloads:
                    continue
                from ..storage.canonical.canonical_store import SQLiteCanonicalStore

                store = SQLiteCanonicalStore(db_conn)
                stamped = [
                    {**p, "source_id": source_id, "writer_class": writer_class} for p in extra_payloads
                ]
                refs = store.upsert_batch(extra_table, [{**p, **door_identity} for p in stamped],
                                          sync_batch_id=sync_batch_id)
                result.messages_created += sum(1 for ref in refs if ref.created)
                for canonical_payload, ref in zip(stamped, refs):
                    if _declined(result, ref, extra_table):
                        continue
                    signal_record = _prepare_signal_record(dict(canonical_payload))
                    signal_record["source_id"] = source_id
                    signal_record["_table"] = extra_table
                    signal_record["writer_class"] = ref.writer_class
                    result.canonical_records.append(signal_record)
        except Exception as exc:
            logger.error("[PIPELINE:CANONICAL] activity upsert failed: %s", exc, exc_info=True)
            result.errors.append({"step": "activity", "error": str(exc)})
        return _finish()

    if source_def.canonical_mapper_id and group == "ai_messages":
        try:
            from ..storage.canonical.ai_chat import CanonicalTablesManager, Canonicalizer

            canonicalizer = Canonicalizer(CanonicalTablesManager(db_conn))
            canonical_result = canonicalizer.canonicalize_staging_batch(
                staging_records,
                source=source_def.canonical_mapper_id,
                batch_size=1000,
                sync_batch_id=sync_batch_id,
                mapping_source_id=source_id,
                writer_class=writer_class,
                writer_app_id=writer_app_id,
                # An export import names its install's dataset (manager._install_door_dataset); else dataset_id.
                writer_dataset_id=door_identity["writer_dataset_id"],
            )
            result.messages_created = int(canonical_result.get("messages_created", 0))
            result.refused.update(canonical_result.get("refused") or {})
            result.conversations_created = int(canonical_result.get("conversations_created", 0))
            mapped = canonical_result.get("canonical_messages")
            if isinstance(mapped, list):
                for msg in mapped:
                    if not isinstance(msg, dict):
                        continue
                    # Table stamp (see conversations branch): canonical
                    # ai_chat rows say sender_type='human' for the owner and
                    # are shape-identical to conversation records otherwise.
                    msg.setdefault("_table", "ai_chat_messages")
                    result.canonical_records.append(msg)
            errors = canonical_result.get("errors")
            if isinstance(errors, list):
                result.errors.extend(errors)
        except Exception as exc:
            logger.error("[PIPELINE:CANONICAL] ai_chat upsert failed: %s", exc, exc_info=True)
            result.errors.append({"step": "ai_chat", "error": str(exc)})
        return _finish()

    if group == "transcripts" and (
        source_def.canonical_mapper_id or getattr(source_def, "canonical_field_map", None)
    ):
        try:
            from ..canonicalization.declared_field_map import build_canonical_mapper
            from ..storage.canonical.canonical_store import SQLiteCanonicalStore

            mapper = build_canonical_mapper(source_def, default_table="transcripts")
            store = SQLiteCanonicalStore(db_conn)
            created = 0
            keep_by_transcript: Dict[str, set[str]] = {}
            for payload in payloads:
                norm = NormalizedRecord(
                    record_id=str(payload.get("transcript_id") or payload.get("record_id") or ""),
                    payload=payload,
                )
                mapped_records = (
                    [(rec.table or "transcripts", dict(rec.payload)) for rec in mapper.map_many(norm)]
                    if mapper
                    else [("transcripts", dict(payload))]
                )
                for target_table, canonical_payload in mapped_records:
                    canonical_payload["source_id"] = source_id
                    ref = store.upsert(target_table, canonical_payload, sync_batch_id=sync_batch_id)
                    if ref.created:
                        created += 1
                    if target_table != "transcript_segments":
                        continue
                    tid = str(canonical_payload.get("transcript_id") or "")
                    sid = str(canonical_payload.get("segment_id") or "")
                    if tid and sid:
                        keep_by_transcript.setdefault(tid, set()).add(sid)
                    signal_record = _prepare_signal_record(dict(canonical_payload))
                    signal_record["source_id"] = source_id
                    signal_record["_table"] = "transcript_segments"
                    signal_record["actor_role"] = "ambient"
                    signal_record["is_from_self"] = 0
                    result.canonical_records.append(signal_record)
            stale_ids: List[str] = []
            for tid, keep in keep_by_transcript.items():
                stale_ids.extend(store.drop_stale_transcript_segments(tid, keep))
            if stale_ids:
                _drop_derived_for_segment_ids(db_conn, stale_ids)
            result.messages_created = created
        except Exception as exc:
            logger.error("[PIPELINE:CANONICAL] transcripts upsert failed: %s", exc, exc_info=True)
            result.errors.append({"step": "transcripts", "error": str(exc)})
        return _finish()

    demo_table_by_group = {
        "schedule": "calendar_events",
        "journal": "journal_entries",
        "profile": "profile_records",
        "financial": "financial_transactions",
        "places": "location_events",
        "documents": "documents",
    }
    if group in demo_table_by_group and (
        source_def.canonical_mapper_id or getattr(source_def, "canonical_field_map", None)
    ):
        table_name = demo_table_by_group[group]
        try:
            from ..canonicalization.declared_field_map import build_canonical_mapper
            from ..storage.canonical.canonical_store import SQLiteCanonicalStore

            mapper = build_canonical_mapper(source_def, default_table=table_name)
            store = SQLiteCanonicalStore(db_conn)
            created = 0
            for payload in payloads:
                norm = NormalizedRecord(record_id=str(payload.get("record_id") or payload.get("event_id") or ""), payload=payload)
                # map_many so a declared fan_out (one canonical row per item in
                # a list field) works on these lanes too; code mappers default
                # it to [map()], so their behavior is unchanged.
                mapped_records = (
                    [(rec.table or table_name, dict(rec.payload)) for rec in mapper.map_many(norm)]
                    if mapper
                    else [(table_name, dict(payload))]
                )
                for target_table, canonical_payload in mapped_records:
                    canonical_payload["source_id"] = source_id
                    # Overwritten, never merged: a mapper can carry payload keys.
                    canonical_payload["writer_class"] = writer_class
                    for key in (*door_identity, "event_time_json", "declared_time_zone"):
                        canonical_payload.pop(key, None)
                    # OD-53: the zone the owner declared for this source, for the store to record
                    # when the row happened. A door write only: an internal replay names no zone,
                    # so a declaration made later never re-dates a row already stored.
                    declared_zone = ({"declared_time_zone": getattr(source_def, "time_zone", None)}
                                     if target_table == "journal_entries" and writer_class is not None else {})
                    ref = store.upsert(target_table, {**canonical_payload, **door_identity, **declared_zone},
                                       sync_batch_id=sync_batch_id)
                    if _declined(result, ref, target_table):
                        continue
                    if ref.created:
                        created += 1
                    signal_record = _prepare_signal_record(dict(canonical_payload))
                    signal_record["source_id"] = source_id
                    # Every row names its table: most of these groups have no
                    # default stamp, and a reader handed an unstamped row guesses
                    # its table from its keys (entry_at reads as a journal entry).
                    signal_record["_table"] = target_table
                    # The row's class after the write: an internal replay (no
                    # door) re-derives under the class the row was written with.
                    signal_record["writer_class"] = ref.writer_class
                    if target_table == "calendar_events":
                        result.events_created += 1
                    result.canonical_records.append(signal_record)
                    if target_table == "journal_entries" and str(canonical_payload.get("place_name") or "").strip():
                        from .journal_location_fanout import (
                            journal_location_event_from_entry,
                            journal_location_signal_record,
                        )

                        loc_row = journal_location_event_from_entry(canonical_payload, source_id=source_id)
                        if loc_row:
                            loc_row["writer_class"] = writer_class
                            loc_ref = store.upsert("location_events", {**loc_row, **door_identity},
                                                   sync_batch_id=sync_batch_id)
                            if _declined(result, loc_ref, "location_events"):
                                continue
                            result.events_created += 1
                            loc_signal = _prepare_signal_record(journal_location_signal_record(loc_row))
                            loc_signal["writer_class"] = loc_ref.writer_class
                            result.canonical_records.append(loc_signal)
            result.messages_created = created
        except Exception as exc:
            logger.error("[PIPELINE:CANONICAL] demo %s upsert failed: %s", group, exc, exc_info=True)
            result.errors.append({"step": group, "error": str(exc)})
        return _finish()

    if group == "contacts" and source_def.canonical_mapper_id:
        try:
            from ..canonicalization.mappers import MAPPER_REGISTRY
            from ..storage.canonical.conversations_tables import ensure_contacts_table, ensure_contact_identifiers_table

            ensure_contacts_table(db_conn)
            ensure_contact_identifiers_table(db_conn)
            mapper_cls = MAPPER_REGISTRY.get(source_def.canonical_mapper_id)
            mapper = mapper_cls() if mapper_cls else None
            # Mapping is pure compute — do it before taking the write gate,
            # then apply the collected rows in one gated batch.
            pending: List[tuple[str, str, str, str, str]] = []
            for payload in payloads:
                norm = NormalizedRecord(
                    record_id=str(payload.get("contact_id") or payload.get("record_id") or ""),
                    payload=payload,
                )
                mapped = dict(mapper.map(norm).payload if mapper else payload)
                contact_id = str(mapped.get("contact_id") or "")
                display_name = str(mapped.get("display_name") or "")
                identifier = str(mapped.get("identifier") or "")
                identifier_type = str(mapped.get("identifier_type") or "email")
                source_record_id = str(mapped.get("source_record_id") or f"{contact_id}:{identifier}")
                if not contact_id or not identifier:
                    continue
                pending.append((contact_id, display_name, identifier, identifier_type, source_record_id))
                result.canonical_records.append(
                    _prepare_signal_record(
                        {
                            "contact_id": contact_id,
                            "display_name": display_name,
                            "identifier": identifier,
                            "identifier_type": identifier_type,
                            "source_id": source_id,
                        }
                    )
                )
            with batched_writes(db_conn):
                for contact_id, display_name, identifier, identifier_type, source_record_id in pending:
                    db_conn.execute(
                        """
                        INSERT INTO contacts (
                            contact_id, dataset_id, source_id, display_name, is_self,
                            source_record_id, ingested_at, sync_batch_id
                        ) VALUES (?, ?, ?, ?, ?, ?, datetime('now'), ?)
                        ON CONFLICT(contact_id) DO UPDATE SET
                            display_name=excluded.display_name,
                            sync_batch_id=excluded.sync_batch_id,
                            ingested_at=excluded.ingested_at,
                            source_record_id=excluded.source_record_id
                        """,
                        (
                            contact_id,
                            dataset_id,
                            CANONICAL_ADDRESS_BOOK_SOURCE_ID,
                            display_name,
                            1 if contact_id == "contact-self" else 0,
                            source_record_id,
                            sync_batch_id,
                        ),
                    )
                    db_conn.execute(
                        """
                        INSERT INTO contact_identifiers (
                            dataset_id, source_id, identifier, identifier_type, contact_id,
                            source_record_id, ingested_at, sync_batch_id
                        ) VALUES (?, ?, ?, ?, ?, ?, datetime('now'), ?)
                        ON CONFLICT(dataset_id, source_id, identifier) DO UPDATE SET
                            contact_id=excluded.contact_id,
                            sync_batch_id=excluded.sync_batch_id,
                            source_record_id=excluded.source_record_id
                        """,
                        (
                            dataset_id,
                            source_id,
                            identifier,
                            identifier_type,
                            contact_id,
                            source_record_id,
                            sync_batch_id,
                        ),
                    )
            result.messages_created = len(result.canonical_records)
        except Exception as exc:
            logger.error("[PIPELINE:CANONICAL] contacts upsert failed: %s", exc, exc_info=True)
            result.errors.append({"step": "contacts", "error": str(exc)})
        return _finish()

    if source_def.canonical_mapper_id:
        logger.warning(
            "[PIPELINE:CANONICAL] unsupported canonical_group_id=%s for source_id=%s",
            group,
            source_id,
        )
        result.errors.append(
            {
                "error": f"unsupported canonical_group_id: {group}",
                "source_id": source_id,
            }
        )
    return _finish()


def load_canonical_records_for_signal(
    db_conn,
    source_def,
    *,
    limit: int = 5000,
) -> List[Dict[str, Any]]:
    """Load canonical rows for signal derivation / reprocess backfill."""
    if not db_conn or not source_def:
        return []

    source_id = source_def.source_id
    group = getattr(source_def, "canonical_group_id", None)
    # Caption archives for a single long video exceed the default 5_000-row
    # reload window. A reprocess that hits this cap never embeds the rest.
    if group == "transcripts" and limit <= 5000:
        limit = 200_000

    if group == "activity":
        # content/hostname/metadata_json are selected so a reprocess/backfill
        # batch carries the same semantic payload a fresh ingest does — without
        # them a backfill re-embeds titles and re-derives nothing new. writer_class
        # too, as for every table that records one: a reload that dropped it would
        # re-derive another app's visit as a row no door wrote.
        writer_col = _writer_class_column(db_conn, "activity_events")
        rows = db_conn.execute(
            f"""
            SELECT event_id, activity_type, url, title, occurred_at, source_id,
                   content, hostname, metadata_json, {writer_col}
            FROM activity_events
            WHERE source_id=?
            ORDER BY occurred_at DESC
            LIMIT ?
            """,
            (source_id, limit),
        ).fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            payload = {
                "event_id": row[0],
                "activity_type": row[1],
                "url": row[2],
                "title": row[3],
                "occurred_at": row[4],
                "source_id": row[5] or source_id,
                "content": row[6],
                "hostname": row[7],
                "metadata_json": row[8],
            }
            record = activity_payload_to_signal_record(payload, source_id=source_id)
            record["writer_class"] = row[9]
            out.append(record)
        return out

    if group == "conversations":
        # Live schema stores event time as event_at (not ts). Carry the
        # owner-identity fields (is_from_self/sender_id/actor_role) so the
        # provenance role gates classify reloaded rows correctly instead of
        # failing closed to OBSERVED (record_role contract, P1.3).
        # writer_class too: a reload that dropped it would re-derive a
        # grantee's 'self' row as the owner's speech.
        writer_col = _writer_class_column(db_conn, "conversation_messages")
        rows = db_conn.execute(
            f"""
            SELECT message_id, conversation_id, sender_type, sender_id,
                   is_from_self, actor_role, content, event_at, source_id,
                   {writer_col}
            FROM conversation_messages
            WHERE source_id=?
            ORDER BY event_at DESC
            LIMIT ?
            """,
            (source_id, limit),
        ).fetchall()
        return [
            {
                "message_id": row[0],
                "conversation_id": row[1],
                "sender_type": row[2],
                "sender_id": row[3],
                "is_from_self": row[4],
                "actor_role": row[5],
                "content": row[6],
                "ts": row[7],
                "event_at": row[7],
                "source_id": row[8] or source_id,
                "writer_class": row[9],
            }
            for row in rows
        ]

    demo_load_sql = {
        "schedule": (
            # is_busy/status are carried through so a reprocess/backfill of
            # availability_scores (which reads them, not a row-count guess)
            # gets real data instead of silently falling back to "assume busy".
            "SELECT event_id, title, starts_at, ends_at, is_busy, status, source_id FROM calendar_events WHERE source_id=? ORDER BY starts_at DESC LIMIT ?",
            lambda row: {
                "event_id": row[0],
                "title": row[1],
                "starts_at": row[2],
                "ends_at": row[3],
                "is_busy": row[4],
                "status": row[5],
                "source_id": row[6] or source_id,
            },
        ),
        # documents has NO signal-reload entry on purpose: it is an owner-only
        # leaf lane (store-and-view only) that must never be loaded to derive
        # signals. Its write path (demo_table_by_group above) is the only route.
        "journal": (
            "SELECT entry_id, entry_at, starts_at, ends_at, mood_tag, category, content, people, place_name, duration, source_id FROM journal_entries WHERE source_id=? ORDER BY entry_at DESC LIMIT ?",
            lambda row: {
                "entry_id": row[0],
                "entry_at": row[1],
                "starts_at": row[2],
                "ends_at": row[3],
                "mood_tag": row[4],
                "category": row[5],
                "content": row[6],
                "people": row[7],
                "place_name": row[8],
                "duration": row[9],
                "source_id": row[10] or source_id,
            },
        ),
        "profile": (
            "SELECT record_id, record_type, title, organization, description, source_id FROM profile_records WHERE source_id=? ORDER BY record_id LIMIT ?",
            lambda row: {
                "record_id": row[0],
                "record_type": row[1],
                "title": row[2],
                "organization": row[3],
                "description": row[4],
                "source_id": row[5] or source_id,
            },
        ),
        "financial": (
            "SELECT transaction_id, account_type, amount, category, description, source_id FROM financial_transactions WHERE source_id=? ORDER BY posted_at DESC LIMIT ?",
            lambda row: {
                "transaction_id": row[0],
                "account_type": row[1],
                "amount": row[2],
                "category": row[3],
                "description": row[4],
                "source_id": row[5] or source_id,
            },
        ),
        "places": (
            "SELECT event_id, place_name, city, region, event_at, source_id FROM location_events WHERE source_id=? ORDER BY event_at DESC LIMIT ?",
            lambda row: {
                "event_id": row[0],
                "place_name": row[1],
                "city": row[2],
                "region": row[3],
                "event_at": row[4],
                "source_id": row[5] or source_id,
            },
        ),
        "transcripts": (
            # Multi-hour caption archives are thousands of rows; the shared
            # 5_000 reload cap would silently drop most of a podcast on
            # reprocess. Page size stays the caller's LIMIT bind.
            """
            SELECT segment_id, transcript_id, content, event_at, actor_role,
                   is_from_self, speaker_id, speaker_label, source_id
            FROM transcript_segments
            WHERE source_id=?
            ORDER BY event_at DESC
            LIMIT ?
            """,
            lambda row: {
                "segment_id": row[0],
                "transcript_id": row[1],
                "content": row[2],
                "event_at": row[3],
                "actor_role": row[4] or "ambient",
                "is_from_self": 0,
                "speaker_id": row[6],
                "speaker_label": row[7],
                "source_id": row[8] or source_id,
                "_table": "transcript_segments",
            },
        ),
        "contacts": (
            """
            SELECT c.contact_id, c.display_name, ci.identifier, ci.identifier_type, c.source_id
            FROM contacts c
            JOIN contact_identifiers ci ON ci.contact_id = c.contact_id AND ci.source_id = c.source_id
            WHERE c.source_id=?
            ORDER BY c.contact_id
            LIMIT ?
            """,
            lambda row: {
                "contact_id": row[0],
                "display_name": row[1],
                "identifier": row[2],
                "identifier_type": row[3],
                "source_id": row[4] or source_id,
            },
        ),
    }
    if group in demo_load_sql:
        sql, mapper = demo_load_sql[group]
        # writer_class caps the role gate; a reload without it would re-derive a
        # grantee's journal or profile row as the owner's own.
        table = _RELOAD_WRITER_CLASS_TABLES.get(group)
        if table:
            sql = sql.replace(f" FROM {table} ", f", {_writer_class_column(db_conn, table)} FROM {table} ", 1)
        rows = db_conn.execute(sql, (source_id, limit)).fetchall()
        out_records = []
        for row in rows:
            record = mapper(row)
            if table:
                record["writer_class"] = row[-1]
            out_records.append(_prepare_signal_record(record))
        return out_records

    # A row the owner keeps from every share (share_excluded, CONTRACTS.md §2.6) is never reloaded
    # into a derivation: nothing derived may carry it. No column (an older database): no filter.
    from ..storage.share_excluded import share_excluded_clause

    excluded = share_excluded_clause(db_conn)

    if group == "ai_messages":
        # writer_class is the role gate's cap: a reprocess/backfill that dropped
        # it would re-derive a grantee's row as the owner's speech.
        writer_col = _writer_class_column(db_conn, "ai_chat_messages")
        rows = db_conn.execute(
            f"""
            SELECT message_id, conversation_id, sender_type, content, event_at, source_id,
                   {writer_col}
            FROM ai_chat_messages
            WHERE source_id=?{excluded}
            ORDER BY event_at DESC
            LIMIT ?
            """,
            (source_id, limit),
        ).fetchall()
        return [
            _prepare_signal_record(
                {
                    "message_id": row[0],
                    "conversation_id": row[1],
                    "sender_type": row[2],
                    "content": row[3],
                    "event_at": row[4],
                    "source_id": row[5] or source_id,
                    "writer_class": row[6],
                }
            )
            for row in rows
        ]

    writer_col = _writer_class_column(db_conn, "ai_chat_messages")
    rows = db_conn.execute(
        f"""
        SELECT message_id, conversation_id, sender_type, content, event_at, source_id,
               {writer_col}
        FROM ai_chat_messages
        WHERE source_id=?{excluded}
        ORDER BY event_at DESC
        LIMIT ?
        """,
        (source_id, limit),
    ).fetchall()
    return [
        _prepare_signal_record(
            {
                "message_id": row[0],
                "conversation_id": row[1],
                "sender_type": row[2],
                "content": row[3],
                "event_at": row[4],
                "source_id": row[5] or source_id,
                "writer_class": row[6],
            }
        )
        for row in rows
    ]


#: Reload groups whose canonical table records a writer class.
_RELOAD_WRITER_CLASS_TABLES = {
    "schedule": "calendar_events",
    "journal": "journal_entries",
    "profile": "profile_records",
    "financial": "financial_transactions",
    "places": "location_events",
}


def _writer_class_column(db_conn, table: str) -> str:
    """``writer_class``, or a NULL literal on a schema that predates the column."""
    try:
        columns = {row[1] for row in db_conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except Exception:  # noqa: BLE001
        columns = set()
    return "writer_class" if "writer_class" in columns else "NULL AS writer_class"


async def run_post_canonical_pipeline(
    *,
    source_def,
    canonical_records: List[Dict[str, Any]],
    sync_batch_id: str,
    tables_manager=None,
    job_names: Optional[List[str]] = None,
    run_signal: bool = True,
    run_enrichment: bool = True,
    force_signal: bool = False,
    # Reports progress THROUGH the enrichment stage. Every layer below already
    # accepted one — the orchestrator, and each job — and this was the single
    # link that dropped it, which is why an import sat at 0% through the one
    # phase that actually takes the time.
    enrichment_progress: Optional[Any] = None,
    enrichment_records: Optional[List[Dict[str, Any]]] = None,
    fill_graph: bool = True,
) -> Dict[str, Any]:
    """Run privacy disclosure, canonical enrichment, then signal derivation.

    ``enrichment_trigger="manual"`` gates BOTH ML lanes (canonical enrichment
    and signal derivation) on the automatic ingest path. The privacy
    disclosure layer always runs. Deliberate invocations (manual process,
    backfill, reprocess) either pass explicit ``job_names`` or set
    ``force_signal=True`` to run the signal lane regardless of trigger.
    """
    from ..enrichment.derived_tables import DerivedTablesManager
    from ..enrichment.orchestrator import EnrichmentOrchestrator, SignalDerivationOrchestrator

    outcome: Dict[str, Any] = {
        "signal_derivation": None,
        "canonical_enrichment": None,
        "privacy_disclosure_layer": None,
    }
    if not canonical_records or not source_def:
        return outcome

    episode_started_at = datetime.now(timezone.utc).isoformat()
    source_id = source_def.source_id
    from ..enrichment.source_overrides import effective_canonical_enrichment_jobs
    from ..sources.canonical_signal_defaults import resolved_signal_derivation_jobs

    signal_jobs = resolved_signal_derivation_jobs(source_def, explicit_jobs=job_names)
    canonical_jobs = effective_canonical_enrichment_jobs(source_def)
    enrichment_trigger = getattr(source_def, "enrichment_trigger", "automatic")
    records_for_signal = list(canonical_records)
    records_for_enrichment = (
        list(enrichment_records) if enrichment_records is not None else list(canonical_records)
    )

    derived = tables_manager
    if derived is None:

        def _build_tables_manager() -> "DerivedTablesManager":
            # Constructing the manager ensures enrichment DDL under the write
            # gate — a blocking OS lock — so it runs on a worker thread with
            # that thread's own connection, never on the event loop.
            # get_db_connection (the canonical, thread-local accessor) is
            # preferred over the bare constructor, whose state.db_conn-global
            # fallback can resolve a stale owner handle.
            try:
                from ..core.state import get_db_connection

                conn = get_db_connection()
            except Exception:
                conn = None
            if conn is not None:
                return DerivedTablesManager(conn=conn)
            return DerivedTablesManager()

        derived = await asyncio.to_thread(_build_tables_manager)

    # Platform Privacy Layer — mandatory, not gated by enrichment_trigger
    try:
        from ..core.state import get_db_connection
        from ..disclosure.field_registry import (
            canonical_table_for_group,
            stamp_canonical_table,
        )
        from ..disclosure.privacy_layer import run_privacy_disclosure_layer

        conn = get_db_connection()
        group_id = getattr(source_def, "canonical_group_id", None)
        canon_table = canonical_table_for_group(group_id)
        if conn and canon_table and canonical_records:
            # A record that declares its own canonical_table keeps it — the group
            # default is a fallback, not an override. See stamp_canonical_table.
            stamp_canonical_table(canonical_records, source_group=group_id)
            # conn is the availability check only — None is passed so the
            # layer's gated sections resolve their own connection on the worker
            # thread they run in, rather than borrowing this one.
            # This stage is per-message model work on CPU and routinely runs
            # longer than everything after it, so it is the one a watcher is
            # most likely to be staring at. It took no callback here, which
            # left the screen holding whatever label the ingest set before it
            # -- "parsing" -- for the entire time. Same gap as enrichment had,
            # one stage earlier.
            def _privacy_progress(done: int, total_msgs: int, stage: str) -> None:
                if enrichment_progress is None:
                    return
                # Adapt to the reporter's shape. The stage carries its own name
                # rather than a CANONICAL_JOBS name; the reporter recognises it
                # and seats it in the slot ahead of the jobs.
                frac = (done / total_msgs * 100.0) if total_msgs else 0.0
                enrichment_progress(done, total_msgs, stage, 0.0, frac)

            outcome["privacy_disclosure_layer"] = await run_privacy_disclosure_layer(
                None,
                canonical_records,
                source_group=getattr(source_def, "canonical_group_id", None),
                progress_callback=_privacy_progress,
            )
    except Exception as exc:
        logger.error("[PIPELINE:PRIVACY] privacy_disclosure_layer failed: %s", exc, exc_info=True)
        outcome["privacy_disclosure_layer"] = {"errors": [str(exc)]}

    if (
        run_enrichment
        and canonical_jobs
        and enrichment_trigger == "automatic"
        and records_for_enrichment
    ):
        try:
            from ..disclosure.field_registry import (
                canonical_table_for_group,
                stamp_canonical_table,
            )

            group_id = getattr(source_def, "canonical_group_id", None)
            canon_table = canonical_table_for_group(group_id)
            if canon_table:
                stamp_canonical_table(records_for_enrichment, source_group=group_id)
            from ..engine import Engine

            enrichment_orchestrator = EnrichmentOrchestrator(tables_manager=derived, engine=Engine())
            outcome["canonical_enrichment"] = await enrichment_orchestrator.run_canonical(
                records_for_enrichment,
                job_names=canonical_jobs,
                progress_callback=enrichment_progress,
            )
        except Exception as exc:
            logger.error("[PIPELINE:ENRICHMENT] post-canonical failed: %s", exc, exc_info=True)
            outcome["canonical_enrichment"] = {"errors": [str(exc)]}

    elif canonical_jobs and enrichment_trigger == "manual":
        logger.debug(
            "[PIPELINE:ENRICHMENT] Skipping canonical enrichment (manual trigger): source_id=%s records=%d",
            source_id,
            len(canonical_records),
        )

    # Signal derivation honors the same manual gate as canonical enrichment,
    # unless the caller deliberately requested it (explicit job_names or
    # force_signal from backfill/reprocess paths).
    signal_gate_open = (
        enrichment_trigger == "automatic" or force_signal or job_names is not None
    )
    # Fill the graph HERE, before the long phase -- and actually do it.
    #
    # The entity data lands early; the graph a person looks at is derived by
    # rebuild_entity_graph. The first version of this marked the graph dirty
    # after canonical enrichment and left the rebuild to the debounced
    # refresher. Two things defeated it, both measured on a live 20-stage
    # import: the mark sat inside the enrichment guard, so an import with
    # nothing left to enrich never marked at all; and the refresher's timer
    # fires ~90s later, by which time signal derivation has raised its
    # in-flight counter and the refresh re-arms itself until derivation ends
    # -- collapsing into the end-of-pipeline rebuild. Zero mid-import
    # rebuilds, every time.
    #
    # So: mark, then rebuild inline while nothing is deriving. ~7-9 minutes on
    # a 17k-edge node, inside the import, which is the point. Skipped when the
    # graph is not dirty, so a re-import that changed nothing pays nothing.
    if canonical_records and fill_graph:
        from ..features.entities.rebuild_subprocess import GraphRebuildStopped

        try:
            from ..features.entities.graph_refresh import mark_graph_dirty, refresh_now_if_dirty

            mark_graph_dirty()
            outcome["graph_fill"] = await asyncio.to_thread(refresh_now_if_dirty)
            logger.info("[PIPELINE:GRAPH] mid-import graph fill: %s", outcome["graph_fill"])
        except GraphRebuildStopped as exc:
            # The node is going down. Swallowed by the handler below, this
            # would start signal derivation -- hours of model work -- in a
            # process that is exiting. Nor may it travel as an ordinary
            # exception: the IngestionManager, the enrichment core and the
            # per-source reprocess loops each catch Exception and would record
            # this import done with its signal lane never run. A BaseException
            # passes all of them; job_runner requeues the job and the upgrade
            # runner leaves its step pending (see ShutdownInterrupt).
            from ..runtime_shutdown import ShutdownInterrupt

            raise ShutdownInterrupt(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 -- the graph must never break ingest
            logger.warning("mid-import graph fill skipped: %s", exc)

    if run_signal and signal_jobs and not signal_gate_open:
        logger.debug(
            "[PIPELINE:SIGNAL_DERIVE] Skipping signal derivation (manual trigger): source_id=%s records=%d",
            source_id,
            len(records_for_signal),
        )
        outcome["signal_derivation"] = {"skipped": "manual_trigger", "jobs_run": 0}
    elif run_signal and signal_jobs:
        try:
            orchestrator = SignalDerivationOrchestrator(tables_manager=derived)
            # Same wiring as enrichment, one phase later. This was the third
            # place in the chain that ACCEPTED a progress callback and was
            # handed none -- and the most costly, because it is the longest
            # phase: a live import sat on "emo 27, 275 of 275" for 37 minutes
            # while this ran topics over 726 records underneath it.
            def _signal_progress(
                processed_count: int,
                total_count: int,
                job_name: str = "",
                job_percent: float = 0.0,
                current_job_progress: float = 0.0,
            ) -> None:
                if enrichment_progress is None:
                    return
                # Named apart from the canonical job of the same name.
                enrichment_progress(
                    processed_count,
                    total_count,
                    f"deriving_{job_name}" if job_name else "deriving",
                    job_percent,
                    current_job_progress,
                )

            outcome["signal_derivation"] = await orchestrator.run_signal_derivation(
                records_for_signal,
                source_id=source_id,
                sync_batch_id=sync_batch_id,
                job_names=job_names,
                progress_callback=_signal_progress,
            )
        except Exception as exc:
            logger.error("[PIPELINE:SIGNAL_DERIVE] post-canonical failed: %s", exc, exc_info=True)
            outcome["signal_derivation"] = {"errors": [str(exc)]}

    # B2.4: one episode per canonical batch (best-effort provenance record).
    # Takes the write gate, so it runs off the event loop; with no conn passed,
    # _record_episode resolves the worker thread's own connection.
    outcome["episode_id"] = await asyncio.to_thread(
        _record_episode,
        source_def=source_def,
        canonical_records=canonical_records,
        sync_batch_id=sync_batch_id,
        started_at=episode_started_at,
    )

    from ..engine.pipeline_memory import flush_engine_model_cache_after_pipeline

    flush_engine_model_cache_after_pipeline()

    # Derived-graph freshness: enrichment just changed mentions/facts/objects,
    # so the materialized graph layers are stale. Debounced — a multi-source
    # sync coalesces into one rebuild after the walk quiets down.
    try:
        from ..features.entities.graph_refresh import mark_graph_dirty

        mark_graph_dirty()
    except Exception as exc:  # noqa: BLE001 — refresh must never break ingest
        logger.debug("graph refresh mark skipped: %s", exc)

    # Derived-drift repairs on the same signal. `run_gc` had NO caller at all —
    # the maintenance pass was itself the stored-but-never-applied pattern, and
    # the corrections inside it (junk embeddings, timeline twins, place-name
    # stub clusters, black holes pointing at reaped entities) are exactly the
    # conditions a new sync recreates. A migration fixes a backlog once; these
    # have to re-run or the numbers drift back.
    #
    # Debounced by the same marker the graph refresh uses, so a multi-source
    # walk coalesces rather than running the sweep per source.
    try:
        from ..features.entities.graph_refresh import mark_gc_due

        mark_gc_due()
    except Exception as exc:  # noqa: BLE001 — maintenance must never break ingest
        logger.debug("gc mark skipped: %s", exc)

    # The owner's inbound truth lane (ingestion/truth_inbound.py): when it is on for this source, queue record ids on
    # the catch-up worker's lane. No model call here; off, this is one engine_config read on a worker thread.
    try:
        from .truth_inbound import after_rows_stored

        queued = await asyncio.to_thread(after_rows_stored, source_def)
        if queued:
            outcome["truth_inbound"] = {"queued_job": queued}
    except Exception as exc:  # noqa: BLE001 — the truth lane must never break ingest
        logger.debug("truth lane enqueue skipped: %s", type(exc).__name__)
    return outcome
