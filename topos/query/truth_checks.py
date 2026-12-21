"""The inbound truth lane's owner-only tables, and the owner's three reads and one write over them.

``truth_checks`` holds one row per checked record: what verify_claim v2 made of it (the reader's main claim, the
verdict, the cited records by table, id, role and date, never their text). An ``unable`` row may be checked again by
the lane (:func:`recheck_reason`: a changed model, effort or reader timeout, or a cooldown; at most
:data:`MAX_ATTEMPTS` checks in all, never once the owner labelled it), in place: the row keeps its id, its week and
its ``created_at``, and ``attempts`` / ``read_timeout_s`` / ``checked_at`` say how many checks it had and how the last
one ran. ``engine_version`` / ``engine_sha16`` stamp every row with the engine build of its last check. ``truth_labels`` holds the owner's
judgement of a claim (true / partly / false and an optional note), one per check; a new submit replaces it. Both
are created lazily on first write, as ``ai_chat_message_facets`` is, so a node that never turns the lane on keeps
neither (no migration). Forward audit events and citation edges are described in
``docs/claim-audit-history.md``; historical checks are never backfilled as new events. Both are in ``data_explorer_tables.OWNER_ONLY_TABLES``: the legacy table tools serve them to
the owner's own app only.

A label also writes one ``verified_claim`` signal object (dimension ``memory``) with the label as its confidence
(1.0 true, 0.5 partly, 0.0 false), the checked record as its source ref and that record's time as ``valid_from``.
It is owner-only with no switch (DISCLOSURE_RULES DR-49): ``disclosure: owner_only`` in its payload, refused below
the owner tier whatever a scope grants (``retrieval._NEVER_BELOW_OWNER``), not indexed for search
(``derived_index.DERIVED_RECORD_TYPES`` does not name it), never read by a share path (they read ``fact`` objects
only), and withheld from the legacy table tools for every caller but the owner's own app. A claim about a contact
is the owner's judgement and never becomes a shareable fact.

The owner's reads (VERIFY_CLAIM_WEEKLY_PROGRAM.md §2a): ``weekly_stats`` answers counts only, never claim text;
``claim_cards`` answers the claims with snippets cut from the cited records' own text at read time, so a record the
owner deleted since stops appearing.
"""
from __future__ import annotations

import json
import re
import sqlite3
import statistics
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import truth_audit
from ..storage.db.write_gate import batched_writes, commit_connection, with_db_write

CHECKS_TABLE = "truth_checks"
LABELS_TABLE = "truth_labels"
TABLES = (CHECKS_TABLE, LABELS_TABLE)

VERDICTS = ("supported", "no_evidence", "unable", "not_checkable")
LABELS = ("true", "partly", "false")
#: Calibrate step 1 (owner, 27 Oct 2026): a card can be dismissed as not worth checking, with one reason from this
#: closed list, instead of being labelled. Kept apart from the labels (a dismissed claim is not true, partly or false:
#: it should not have been a claim), never a ``verified_claim`` object, and counted by reason in the weekly readout so
#: the reason a kind of claim keeps surfacing can be found without reading notes.
DISMISSALS_TABLE = "truth_dismissals"
DISMISS_REASONS = ("someone_else", "not_a_claim", "trivial", "misread", "private", "other")
#: A skip is recorded too (owner, 27 Oct 2026): the card stays on the list, and the weekly readout counts skips by reason
#: to find where a card or a claim fails the owner. One row per skip (a card skipped three times is its own signal);
#: ``reason`` is optional (NULL: skipped without saying why); ``evidence_opened``: whether "What it leaned on" was open.
SKIPS_TABLE = "truth_skips"
SKIP_REASONS = ("dont_know", "unclear_claim", "need_context", "not_now")
#: The lane's denominator (owner, 27 Oct 2026: a starved lane read like a quiet one): per local day and truth source,
#: what the lane's batches did with the rows they were given. ``unresolved`` holds rows a batch deferred or skipped
#: before their source was known.
LANE_DAILY_TABLE = "truth_lane_daily"
LANE_COUNTS = ("queued", "gated", "checked", "deferred", "skipped", "paused")
#: Records whose check the machine could not finish (owner, 7 Dec 2026: "a timeout never loses work"). A check that
#: ends on the host (no load, no first token, tokens stopped, the deadline, the host gone) is not stored and spends no
#: attempt: the record is held here and owed again at ``retry_at``, even once it is older than the lane's window. The
#: row goes when a check of the record is stored, or the record is no longer one the lane checks.
DEFERRED_TABLE = "truth_deferred"
#: The first wait after a deferral, doubled for each one after, never more than DEFER_MAX_S.
DEFER_BASE_S = 600
DEFER_MAX_S = 6 * 3600
#: ``model_unavailable:<cause>`` causes that are the machine's, not the model's: the host did not load the model,
#: send a first token, keep sending, or answer at all, or the request ran out of time. A 5xx from the host is the
#: machine's too (Ollama answers 500 when a model does not fit). A 4xx (an unknown model), an unparseable or
#: non-object reply and the wallet's causes are not.
MACHINE_CAUSES = frozenset({"deadline", "TimeoutError", "timeout", "load_timeout", "stalled", "stream_error", "URLError",
                            "IncompleteRead", "RemoteDisconnected", "ConnectionResetError", "ConnectionAbortedError",
                            "ConnectionRefusedError", "BrokenPipeError", "OSError"})
#: ``operational:<class>`` causes that are the machine's: the node's own database busy or slow under the check.
MACHINE_OPERATIONAL = frozenset({"TimeoutError", "OperationalError"})


def machine_caused(reason: Any) -> bool:
    """Whether an ``unable`` reason is the machine's (see MACHINE_CAUSES): such a check is deferred, not stored, and a
    stored row with such a reason (from builds before deferral) is checked again past MAX_ATTEMPTS."""
    text = str(reason or "")
    if text == "deadline":
        return True
    kind, _, cause = text.partition(":")
    if kind == "model_unavailable":
        return cause in MACHINE_CAUSES or (cause.startswith("http_5") and cause[5:].isdigit())
    return kind == "operational" and cause in MACHINE_OPERATIONAL
#: Which cards the owner sees by default: their own claims (the lane checks only those from step 1 on; contacts'
#: claims checked by earlier builds stay stored and appear with ``speakers: "all"``).
CARD_SPEAKERS = ("owner", "all")
LABEL_CONFIDENCE = {"true": 1.0, "partly": 0.5, "false": 0.0}
OBJECT_TYPE = "verified_claim"
OBJECT_DIMENSION = "memory"
EXTRACTOR_VERSION = "truth_inbound_v1"
SNIPPET_CHARS = 400
STATEMENT_CHARS = 1000
#: The most cards one read returns. 500 (was 50): the node returns every open claim and the app chooses how many to
#: show; on 27 Oct 2026 105 cards waited behind the 50 cap, and the owner never saw the other 55.
MAX_CARDS = 500
MAX_WEEKS = 8
MAX_NOTE_CHARS = 1000

#: The truth sources and where their rows live. ``transcripts`` is the owner's voice transcripts (VoxTerm, stored as
#: conversation rows) and transcript segments that are someone's speech; an ``ambient`` segment (a YouTube caption,
#: a room the owner only overheard) is nobody's statement to the owner and is not checked.
CONVERSATION_SOURCE_IDS = {"imessage": ("imessage",), "signal": ("signal",), "transcripts": ("voxterm_transcripts",)}
#: The parser every voice-transcript source shares: VoxTerm's own source and any connector-declared source that sends
#: its shape (``ingestion/parsers/voxterm_parser.py``). An installed source with this parser is a ``transcripts``
#: source too; before this, only the literal ``voxterm_transcripts`` was, and an app's transcript was never checked.
TRANSCRIPT_PARSER_ID = "voxterm.transcript.v1"
#: Checked table -> (id column, time column, conversation column or None).
CHECKED_TABLES = {
    "conversation_messages": ("message_id", "event_at", "conversation_id"),
    "journal_entries": ("entry_id", "entry_at", None),
    "transcript_segments": ("segment_id", "event_at", "transcript_id"),
}
_TEXT_COLUMNS = ("content", "summary_text", "title", "description", "text")

_DDL = (
    f"""CREATE TABLE IF NOT EXISTS {CHECKS_TABLE} (
        check_id TEXT PRIMARY KEY,
        record_table TEXT NOT NULL,
        record_id TEXT NOT NULL,
        conversation_id TEXT,
        source TEXT NOT NULL,
        speaker_kind TEXT NOT NULL CHECK (speaker_kind IN ('owner', 'contact')),
        week TEXT NOT NULL,
        category TEXT,
        claim_text TEXT,
        verdict TEXT NOT NULL CHECK (verdict IN ('supported', 'no_evidence', 'unable', 'not_checkable')),
        reason TEXT,
        cited_refs_json TEXT NOT NULL DEFAULT '[]',
        effort TEXT,
        model TEXT,
        latency_ms REAL,
        created_at TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 1,
        read_timeout_s REAL,
        checked_at TEXT,
        engine_version TEXT,
        engine_sha16 TEXT,
        contradicted INTEGER
    )""",
    f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{CHECKS_TABLE}_record ON {CHECKS_TABLE}(record_table, record_id)",
    f"CREATE INDEX IF NOT EXISTS idx_{CHECKS_TABLE}_week ON {CHECKS_TABLE}(week, created_at)",
    f"""CREATE TABLE IF NOT EXISTS {LABELS_TABLE} (
        label_id TEXT PRIMARY KEY,
        check_id TEXT NOT NULL UNIQUE,
        label TEXT NOT NULL CHECK (label IN ('true', 'partly', 'false')),
        note TEXT,
        labelled_at TEXT NOT NULL
    )""",
    f"""CREATE TABLE IF NOT EXISTS {DISMISSALS_TABLE} (
        dismissal_id TEXT PRIMARY KEY,
        check_id TEXT NOT NULL UNIQUE,
        reason TEXT NOT NULL CHECK (reason IN ('someone_else', 'not_a_claim', 'trivial', 'misread', 'private', 'other')),
        note TEXT,
        dismissed_at TEXT NOT NULL
    )""",
    f"""CREATE TABLE IF NOT EXISTS {SKIPS_TABLE} (
        skip_id TEXT PRIMARY KEY,
        check_id TEXT NOT NULL,
        reason TEXT CHECK (reason IS NULL OR reason IN ('dont_know', 'unclear_claim', 'need_context', 'not_now')),
        evidence_opened INTEGER,
        skipped_at TEXT NOT NULL
    )""",
    f"CREATE INDEX IF NOT EXISTS idx_{SKIPS_TABLE}_check ON {SKIPS_TABLE}(check_id)",
    f"""CREATE TABLE IF NOT EXISTS {LANE_DAILY_TABLE} (
        day TEXT NOT NULL,
        source TEXT NOT NULL,
        queued INTEGER NOT NULL DEFAULT 0,
        gated INTEGER NOT NULL DEFAULT 0,
        checked INTEGER NOT NULL DEFAULT 0,
        deferred INTEGER NOT NULL DEFAULT 0,
        skipped INTEGER NOT NULL DEFAULT 0,
        paused INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (day, source)
    )""",
    f"""CREATE TABLE IF NOT EXISTS {DEFERRED_TABLE} (
        record_table TEXT NOT NULL,
        record_id TEXT NOT NULL,
        cause TEXT,
        deferrals INTEGER NOT NULL DEFAULT 1,
        first_at TEXT NOT NULL,
        last_at TEXT NOT NULL,
        retry_at TEXT NOT NULL,
        PRIMARY KEY (record_table, record_id)
    )""",
) + truth_audit.DDL
#: Columns added after 1.5.19 shipped the table: added in place, on first use, to a table an earlier build created
#: (the table itself was created lazily, with no migration, so its columns are too). ``attempts`` counts the checks
#: of the record (1 for every row stored before retries existed); ``read_timeout_s`` is the reader cap the last check
#: ran with (NULL for a row stored before it was recorded, or for a row the gate refused without a model call);
#: ``checked_at`` is when the last check ran (NULL: ``created_at``). ``engine_version`` / ``engine_sha16`` name the
#: engine build of the last check: ``verify_v2.VERSION`` and ``verify_v2.engine_sha16()`` (one digest over the four
#: engine files of ``verify_v2.ENGINE_MANIFEST``; before 27 Oct 2026 the digest of ``verify_v2.py`` alone; NULL on rows
#: stored before the stamp), so the weekly eval tells builds apart by stamp rather than by time.
#: ``contradicted`` (27 Oct 2026): 1 when the engine answered "contradicted" (only for a category the owner opted in,
#: ``verify_v2.CONTRADICTION_CATEGORIES``). The verdict column keeps its four values (its CHECK cannot change in place):
#: such a row is ``no_evidence`` with reason ``contradicted`` and this flag set.
#: Lean v3 increment B (27 Oct 2026), six more, each with a reader this quarter and none a migration:
#: ``reading_json`` is what the reader made of the utterance (``verify_v2.claim_dict`` per claim, under the row's
#: category), stored once so a re-check runs retrieval and the judge from it and never the reader again; ``polarity``
#: (+1 affirms, -1 denies; NULL when ``verify_v2.READ_POLARITY`` was off at the read) and ``claim_key``
#: (``verify_v2.claim_key``: the proposition, polarity-blind) group the owner's repeated statements into one card, with
#: a statement and its negation always two groups; ``said_at`` is the record's own time with its offset, so no later
#: read joins the source table for it; ``group_override`` is set to the row's own check_id by the owner's "Not the same"
#: (a split: the row is its own group from then on; nothing else changes); ``owner_labels_shown`` is how many of the
#: owner's labels the check was shown as evidence (``verify_v2.LABELS_AS_EVIDENCE``), so the weekly readout scores
#: accuracy only on rows the owner's own judgement did not back. Increment C adds ``due_at``: when a plan's window
#: closes (``verify_v2.due_at_for``), for the main claim of a reading whose type is ``intention``; the row waits as
#: ``unable`` / ``waiting_until:<due + grace>`` and is checked once that moment has passed, as of that moment.
_ADDED_COLUMNS = (("attempts", "INTEGER NOT NULL DEFAULT 1"), ("read_timeout_s", "REAL"), ("checked_at", "TEXT"),
                  ("engine_version", "TEXT"), ("engine_sha16", "TEXT"), ("contradicted", "INTEGER"),
                  ("reading_json", "TEXT"), ("polarity", "INTEGER"), ("claim_key", "TEXT"), ("said_at", "TEXT"),
                  ("group_override", "TEXT"), ("owner_labels_shown", "INTEGER"), ("due_at", "TEXT"),
                  # TRUST_FIRST (verify_v2): 1 = an owner claim nothing backed or went against, taken as true.
                  ("trusted", "INTEGER"))
WAITING = "waiting_until:"  # the reason prefix of a plan's placeholder row
#: Added to ``truth_labels`` by step 1: whether the owner says the cited evidence shows the claim (1 / 0; NULL when not
#: asked: the card was not "backed", or the owner did not answer).
_ADDED_LABEL_COLUMNS = (("evidence_ok", "INTEGER"),)
#: An ``unable`` row is checked again at most until it has had this many checks in all.
MAX_ATTEMPTS = 3


class TruthRequestError(ValueError):
    """A request the store refuses; ``str(exc)`` is a fixed code, never the input."""


# --- tables ---------------------------------------------------------------------------------------------------------
def _present(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def tables_present(conn: sqlite3.Connection) -> bool:
    return all(_present(conn, t) for t in TABLES)


def _missing_columns(conn: sqlite3.Connection) -> List[Tuple[str, str, str]]:
    out = []
    for table, added in ((CHECKS_TABLE, _ADDED_COLUMNS), (LABELS_TABLE, _ADDED_LABEL_COLUMNS)):
        have = set(_columns(conn, table))
        out += [(table, name, decl) for name, decl in added if name not in have]
    return out


def ensure_tables(conn: sqlite3.Connection) -> None:
    """Create the tables on first use, and add the later tables and columns to what an earlier build created. The
    probes are reads, so a node that has everything takes no write gate."""
    if (tables_present(conn) and all(_present(conn, t) for t in (DISMISSALS_TABLE, SKIPS_TABLE, LANE_DAILY_TABLE, DEFERRED_TABLE, truth_audit.EVENTS, truth_audit.EDGES))
            and not _missing_columns(conn)):
        return
    with with_db_write():
        for statement in _DDL:
            conn.execute(statement)
        for table, name, decl in _missing_columns(conn):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        commit_connection(conn)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_week(when: Optional[datetime] = None) -> str:
    """The ISO week (Monday start) in the node's local time, e.g. ``2026-W43``."""
    local = (when or now_utc()).astimezone()
    year, week, _ = local.isocalendar()
    return f"{year}-W{week:02d}"


def instant(value: Any) -> Optional[datetime]:
    """A stored time as an aware UTC instant: the one reading of the checked tables' times, shared with the engine
    (``verify_v2`` imports it). None for an empty, date-only or unreadable value: a bare date is not an instant.

    A naive time (no offset, no ``Z``) is the node's LOCAL time. Until 27 Oct 2026 this module read naive as UTC
    while ``verify_v2._instant`` read it as local, so the reader's date and the as-of cutoff could disagree about the
    same row. A read-only census of the owner's node that day decided the rule: ``conversation_messages.event_at``
    is written with an offset (98,502 of 98,568 rows; 59 ``Z``; 7 naive, all voice transcripts), while every
    ``journal_entries.entry_at`` (616 of 616) is naive, because the journal normaliser strips an entry's offset without
    converting it, so the stored value is the wall clock where it was written, i.e. local. Reading it as UTC had put
    every journal entry five hours early."""
    text = str(value or "").strip()
    if len(text) <= 10:
        return None
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when.astimezone(timezone.utc)  # a naive time is local: astimezone() applies the node's own zone


_aware = instant  # the old name


def with_offset(value: Any) -> Optional[str]:
    """A stored time as ISO 8601 with the node's local offset (``said_at``)."""
    when = instant(value)
    return when.astimezone().isoformat() if when else None


# --- records --------------------------------------------------------------------------------------------------------
def _columns(conn: sqlite3.Connection, table: str) -> List[str]:
    return [str(r[1]) for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()]


def _row(conn: sqlite3.Connection, table: str, id_column: str, record_id: str) -> Optional[Dict[str, Any]]:
    """One row by id. ``table`` and ``id_column`` come only from closed registries, never from a caller."""
    if not _present(conn, table):
        return None
    cursor = conn.execute(f'SELECT * FROM "{table}" WHERE "{id_column}"=? LIMIT 1', (record_id,))
    found = cursor.fetchone()
    if found is None:
        return None
    return dict(zip([d[0] for d in cursor.description], found))


def _written_by_owner_door(row: Dict[str, Any]) -> bool:
    from ..features.provenance.writer_class import is_owner_writer

    return is_owner_writer(row.get("writer_class")) if "writer_class" in row else True


def _owner_row(table: str, row: Dict[str, Any]) -> bool:
    """Whether the owner said this row, by the rule retrieval applies to a whole row: a journal entry is the owner's
    by construction; a message or segment is the owner's only when typed so (``is_from_self``) and written by an
    owner door. Anything else is not the owner's: never guess authored."""
    if table == "journal_entries":
        return True
    if row.get("is_from_self") in (1, True, "1"):
        return _written_by_owner_door(row)
    if table == "conversation_messages" and str(row.get("sender_id") or "").strip().lower() == "self":
        return _written_by_owner_door(row)
    return False


def _contact_name(conn: sqlite3.Connection, sender_id: str, cache: Dict[str, Optional[str]]) -> Optional[str]:
    """A sender's display name through the owner's contacts, or None. A raw identifier is never a name here: it
    would reach the reader (and, on the hosted model, a provider) and the owner's screen as a phone number."""
    if not sender_id:
        return None
    if sender_id not in cache:
        name = None
        try:
            found = conn.execute(
                "SELECT c.display_name FROM contact_identifiers ci JOIN contacts c ON c.contact_id = ci.contact_id "
                "WHERE ci.identifier = ? AND c.display_name IS NOT NULL AND TRIM(c.display_name) != '' LIMIT 1",
                (sender_id,),
            ).fetchone()
            name = str(found[0]).strip() if found else None
        except sqlite3.Error:
            name = None
        cache[sender_id] = name
    return cache[sender_id]


def installed_transcript_source_ids(conn: Optional[sqlite3.Connection]) -> Tuple[str, ...]:
    """The installed, active sources whose definition names the transcript parser. Empty without a connection or the
    installs table; never raises."""
    if conn is None or not _present(conn, "source_runtime_installs"):
        return ()
    try:
        rows = conn.execute(
            "SELECT source_id, source_definition_json FROM source_runtime_installs"
            " WHERE is_active = 1 AND status IN ('installed', 'active', 'ready')"
        ).fetchall()
    except sqlite3.Error:
        return ()
    found = set()
    for source_id, definition in rows:
        try:
            payload = json.loads(definition) if isinstance(definition, str) else (definition or {})
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("parser_id") == TRANSCRIPT_PARSER_ID and source_id:
            found.add(str(source_id))
    return tuple(sorted(found))


def conversation_source_ids(name: str, conn: Optional[sqlite3.Connection] = None) -> Tuple[str, ...]:
    """The ``conversation_messages`` source ids a truth source covers, installed transcript sources included."""
    ids = CONVERSATION_SOURCE_IDS.get(name, ())
    if name == "transcripts":
        ids = tuple(dict.fromkeys(ids + installed_transcript_source_ids(conn)))
    return ids


def truth_source(table: str, row: Dict[str, Any], conn: Optional[sqlite3.Connection] = None) -> Optional[str]:
    """Which truth source a checked row belongs to, or None when the lane does not check it. Without ``conn`` an
    installed transcript source is not recognised."""
    if table == "journal_entries":
        return "journal"
    if table == "transcript_segments":
        return "transcripts" if str(row.get("actor_role") or "ambient") != "ambient" else None
    if table == "conversation_messages":
        source_id = str(row.get("source_id") or "")
        found = next((name for name, ids in CONVERSATION_SOURCE_IDS.items() if source_id in ids), None)
        if found is None and source_id and source_id in installed_transcript_source_ids(conn):
            return "transcripts"
        return found
    return None


def load_record(conn: sqlite3.Connection, table: str, record_id: str,
                names: Optional[Dict[str, Optional[str]]] = None) -> Optional[Dict[str, Any]]:
    """A checked row as the lane and the cards need it, or None when it is gone or not a row the lane checks."""
    spec = CHECKED_TABLES.get(table)
    if spec is None:
        return None
    id_column, time_column, conversation_column = spec
    row = _row(conn, table, id_column, record_id)
    if row is None:
        return None
    source = truth_source(table, row, conn)
    if source is None:
        return None
    owner = _owner_row(table, row)
    name = None
    if not owner:
        cache = names if names is not None else {}
        name = (_contact_name(conn, str(row.get("sender_id") or ""), cache) if table == "conversation_messages"
                else (str(row.get("speaker_label") or "").strip()[:60] or None))
    return {
        "table": table, "record_id": str(record_id), "source": source, "owner": owner, "name": name,
        "text": str(row.get("content") or ""), "at": row.get(time_column),
        "conversation_id": str(row.get(conversation_column) or "") or None if conversation_column else None,
        "row": row,
    }


def speaker_for_reader(record: Dict[str, Any]) -> str:
    return "owner" if record["owner"] else (record.get("name") or "a contact")


def speaker_for_card(record: Dict[str, Any]) -> str:
    return "you" if record["owner"] else (record.get("name") or "a contact")


def previous_turns(conn: sqlite3.Connection, record: Dict[str, Any], limit: int = 6,
                   names: Optional[Dict[str, Optional[str]]] = None) -> List[Dict[str, str]]:
    """The ``limit`` rows of the same conversation before this one, oldest first, as ``{speaker, text}``. A journal
    entry has no conversation, so it gets none."""
    table = record["table"]
    id_column, time_column, conversation_column = CHECKED_TABLES[table]
    if not conversation_column or not record.get("conversation_id"):
        return []
    at = str(record.get("at") or "")
    cursor = conn.execute(
        f'SELECT * FROM "{table}" WHERE "{conversation_column}"=? AND "{id_column}"!=? '
        f'AND ("{time_column}" < ? OR ("{time_column}" = ? AND "{id_column}" < ?)) '
        f'ORDER BY "{time_column}" DESC, "{id_column}" DESC LIMIT ?',
        (record["conversation_id"], record["record_id"], at, at, record["record_id"], int(limit)),
    )
    keys = [d[0] for d in cursor.description]
    cache = names if names is not None else {}
    turns = []
    for found in reversed(cursor.fetchall()):
        row = dict(zip(keys, found))
        text = str(row.get("content") or "").strip()
        if not text:
            continue
        if _owner_row(table, row):
            speaker = "owner"
        elif table == "conversation_messages":
            speaker = _contact_name(conn, str(row.get("sender_id") or ""), cache) or "a contact"
        else:
            speaker = str(row.get("speaker_label") or "").strip()[:60] or "a contact"
        turns.append({"speaker": speaker, "text": text[:STATEMENT_CHARS]})
    return turns


def synthetic_delivery(text: str) -> bool:
    """TOPOS delivery probes have both a machine marker and a synthetic canary declaration."""
    return bool(re.search(r"\bTOPOS-P0-\d{8}-\d{4}\b", text, re.I)
                and re.search(r"\bsynthetic\b[^\n]{0,80}\bcanary\b", text, re.I))


def trust_repairs(conn: sqlite3.Connection) -> Dict[str, str]:
    """Pending automatic corrections. Never decide a disputed claim or replace an owner decision."""
    if not tables_present(conn):
        return {}
    dismissed, join = _dismissal_join(conn)
    corrections = {}
    rows = conn.execute(
        f"SELECT c.check_id, c.claim_text, c.verdict, c.contradicted, c.trusted, c.cited_refs_json, "
        f"c.reason, c.record_table, c.record_id, c.due_at FROM {CHECKS_TABLE} c "
        f"LEFT JOIN {LABELS_TABLE} l ON l.check_id=c.check_id{join} "
        f"WHERE c.speaker_kind='owner' AND c.verdict!='not_checkable' AND l.check_id IS NULL "
        f"AND {dismissed} IS NULL AND (c.claim_text LIKE '%TOPOS-P0-%' OR "
        f"(c.verdict='no_evidence' AND NOT COALESCE(c.trusted,0) AND NOT COALESCE(c.contradicted,0)) "
        f"OR c.source='journal')")
    for cid, text, verdict, against, trusted, refs, reason, table, rid, due in rows:
        record = load_record(conn, table, rid)
        if not record or not record["owner"]:
            continue
        if synthetic_delivery(record["text"]) or synthetic_delivery(text or ""):
            corrections[cid] = "synthetic_delivery"
        elif (verdict == "no_evidence" and not trusted and not against and (text or "").strip()
              and not due and reason not in ("contradicted", "partial_support") and not str(reason or "").startswith("waiting_until:")
              and (refs or "[]").strip() == "[]"):
            corrections[cid] = "trust"
    return corrections


def repair_trust(conn: sqlite3.Connection) -> Dict[str, int]:
    """Local upgrade. Retain the record and check for deduplication, never create personal labels."""
    if not tables_present(conn):
        return {}
    ensure_tables(conn)
    with batched_writes(conn):
        # Acquire SQLite's writer reservation before selecting unreviewed rows.
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        changes = trust_repairs(conn)
        for cid, action in changes.items():
            previous_verdict = conn.execute(
                f"SELECT verdict FROM {CHECKS_TABLE} WHERE check_id=?", (cid,)
            ).fetchone()[0]
            if action == "trust":
                conn.execute(f"UPDATE {CHECKS_TABLE} SET trusted=1 WHERE check_id=?", (cid,))
            else:
                conn.execute(f"UPDATE {CHECKS_TABLE} SET verdict='not_checkable', reason='not_checkable:synthetic_delivery', "
                             "trusted=NULL, contradicted=NULL, cited_refs_json='[]' WHERE check_id=?", (cid,))
            truth_audit.append(conn, cid, "correction", now_utc().isoformat(),
                               reason=action, previous_verdict=previous_verdict)
    return {k: sum(a == k for a in changes.values()) for k in ("synthetic_delivery", "trust")}


def _cited_text(conn: sqlite3.Connection, table: str, record_id: str) -> Optional[Dict[str, Any]]:
    """A cited record's own text and source, read now; None when it no longer exists."""
    if table == CHECKS_TABLE:
        earlier = _row(conn, CHECKS_TABLE, "check_id", record_id)
        if not earlier or earlier["speaker_kind"] != "owner":
            return None
        original = load_record(conn, earlier["record_table"], earlier["record_id"])
        if not original or not original["owner"]:
            return None
        return {"text": original["text"], "source": "Earlier claim"}
    if table == "derived":
        # Older retrieval rows lost their table name. Resolve only unambiguous references
        # in the owner evidence sources. Never guess among colliding record IDs.
        matches = [_cited_text(conn, name, record_id) for name in (
            "conversation_messages", "journal_entries", "ai_chat_messages", "activity_events",
            "transcript_segments", "location_events", "signal_objects")]
        entity = _row(conn, "entities", "entity_id", record_id)
        if entity:
            matches.append({"source": "Entity", "text": str(entity.get("canonical_name") or "")})
        live = [match for match in matches if match is not None]
        return live[0] if len(live) == 1 else {"source": "derived", "text": ""}
    if table in ("signal_objects", "verified_claim"):
        found = _row(conn, "signal_objects", "object_id", record_id)
        if found is None:
            return None
        try:
            payload = json.loads(found.get("payload_json") or "{}")
        except ValueError:
            payload = {}
        text = next((payload[k] for k in ("quote", "object_value", "claim", "summary_text", "text", "goal_text")
                     if isinstance(payload, dict) and isinstance(payload.get(k), str) and payload[k].strip()), "")
        if text.startswith("{"):
            try:
                value = json.loads(text)
            except ValueError:
                value = None
            if isinstance(value, dict):
                text = next((value[k] for k in ("activity", "text", "description", "value", "item")
                             if isinstance(value.get(k), str)), "")
        return {"text": text, "source": str(found.get("object_type") or "derived")}
    from ..storage.adapters.sqlite.stores import _NATIVE_ID_COL

    id_column = _NATIVE_ID_COL.get(table)
    if id_column is None:
        return {"text": "", "source": table}
    found = _row(conn, table, id_column, record_id)
    if found is None:
        return None
    column = next((c for c in _TEXT_COLUMNS if found.get(c)), None)
    if not column and table == "location_events":
        column = "place_name"
    source = truth_source(table, found, conn) or str(found.get("source_id") or "") or table
    return {"text": str(found.get(column) or "") if column else "", "source": source}


# --- writes ---------------------------------------------------------------------------------------------------------
def already_checked(conn: sqlite3.Connection, table: str, record_id: str) -> bool:
    if not _present(conn, CHECKS_TABLE):
        return False
    return conn.execute(f"SELECT 1 FROM {CHECKS_TABLE} WHERE record_table=? AND record_id=?",
                        (table, record_id)).fetchone() is not None


def record_check(conn: sqlite3.Connection, check: Dict[str, Any]) -> Optional[str]:
    """Store one check; returns its id, or None when the record was already checked (one row per record: a later
    check of an ``unable`` row goes through :func:`recheck`)."""
    ensure_tables(conn)
    if check.get("verdict") not in VERDICTS or check.get("speaker_kind") not in ("owner", "contact"):
        raise TruthRequestError("invalid_check")
    check_id = uuid.uuid4().hex
    created = now_utc()
    with batched_writes(conn):
        cursor = conn.execute(
            f"INSERT OR IGNORE INTO {CHECKS_TABLE} (check_id, record_table, record_id, conversation_id, source, "
            "speaker_kind, week, category, claim_text, verdict, reason, cited_refs_json, effort, model, latency_ms, "
            "created_at, attempts, read_timeout_s, checked_at, engine_version, engine_sha16, contradicted, "
            "reading_json, polarity, claim_key, said_at, owner_labels_shown, due_at, trusted) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (check_id, check["record_table"], check["record_id"], check.get("conversation_id"), check["source"],
             check["speaker_kind"], iso_week(created), check.get("category"), check.get("claim_text"),
             check["verdict"], check.get("reason"), json.dumps(check.get("cited_refs") or []), check.get("effort"),
             check.get("model"), check.get("latency_ms"), created.isoformat(), check.get("read_timeout_s"),
             created.isoformat(), check.get("engine_version"), check.get("engine_sha16"),
             1 if check.get("contradicted") else None, *_reading_columns(check), 1 if check.get("trusted") else None),
        )
        if cursor.rowcount:
            truth_audit.append(conn, check_id, "attempt", created.isoformat(), check=check)
        commit_connection(conn)
    return check_id if cursor.rowcount else None


def _reading_columns(check: Dict[str, Any]) -> Tuple[Optional[str], Optional[int], Optional[str], Optional[str], Optional[int], Optional[str]]:
    """``(reading_json, polarity, claim_key, said_at, owner_labels_shown, due_at)`` of a check row as the lane built it."""
    reading = check.get("reading_json")
    polarity = check.get("polarity")
    shown = check.get("owner_labels_shown")
    return (str(reading) if reading else None, int(polarity) if polarity in (1, -1) else None,
            str(check["claim_key"]) if check.get("claim_key") else None, str(check["said_at"]) if check.get("said_at") else None,
            int(shown) if shown is not None else None, str(check["due_at"]) if check.get("due_at") else None)


# --- re-checks of unable rows -----------------------------------------------------------------------------------------
#: What a check ran with, as the lane compares it: (model label, effort, reader timeout in seconds).
Signature = Tuple[Optional[str], Optional[str], Optional[float]]


def state_columns(conn: sqlite3.Connection) -> str:
    """The re-check columns of ``truth_checks c`` as a select list, on a table an earlier build created too (a column
    it lacks reads as its default), and with or without the labels table: check id, verdict, model, effort, reader
    timeout, attempts, last check time, labelled."""
    have = set(_columns(conn, CHECKS_TABLE))
    col = lambda name, fallback: f"c.{name}" if name in have else fallback  # noqa: E731
    labelled = (f"EXISTS (SELECT 1 FROM {LABELS_TABLE} l WHERE l.check_id = c.check_id)"
                if _present(conn, LABELS_TABLE) else "0")
    return (f"c.check_id, c.verdict, c.model, c.effort, {col('read_timeout_s', 'NULL')}, "
            f"COALESCE({col('attempts', 'NULL')}, 1), COALESCE({col('checked_at', 'NULL')}, c.created_at), {labelled}, "
            f"{col('reading_json', 'NULL')}, c.category, c.reason, {col('due_at', 'NULL')}")


_STATE_KEYS = ("check_id", "verdict", "model", "effort", "read_timeout_s", "attempts", "checked_at", "labelled",
               "reading_json", "category", "reason", "due_at")


def state_of(found: Iterable[Any]) -> Dict[str, Any]:
    """A :func:`state_columns` row as a dict."""
    state = dict(zip(_STATE_KEYS, found))
    state["attempts"] = int(state["attempts"] or 1)
    state["labelled"] = bool(state["labelled"])
    return state


def check_state(conn: sqlite3.Connection, table: str, record_id: str) -> Optional[Dict[str, Any]]:
    """What the store holds for one record, for the lane's re-check decision; None when it has no row."""
    if not _present(conn, CHECKS_TABLE):
        return None
    found = conn.execute(f"SELECT {state_columns(conn)} FROM {CHECKS_TABLE} c WHERE c.record_table=? AND c.record_id=?",
                         (table, record_id)).fetchone()
    return state_of(found) if found is not None else None


def recheck_reason(state: Optional[Dict[str, Any]], signature: Signature, *, now: Optional[datetime] = None,
                   cooldown_s: float) -> Optional[str]:
    """Why the lane should check a stored row again, or None. Only an ``unable`` row the owner has not labelled, with
    fewer than :data:`MAX_ATTEMPTS` checks or a machine-caused reason (:func:`machine_caused`), is checked again: at once when the lane's model, effort or reader timeout
    is not the one its last check ran with (a timeout the row does not record differs from every timeout), else once
    ``cooldown_s`` has passed since that check."""
    if not state or state.get("verdict") != "unable" or state.get("labelled"):
        return None
    if int(state.get("attempts") or 1) >= MAX_ATTEMPTS and not machine_caused(state.get("reason")):
        return None
    reason = str(state.get("reason") or "")
    if reason.startswith(WAITING):  # a plan's placeholder: checked once its window and the grace have passed, never before
        ready_at = instant(reason[len(WAITING):])
        return "due" if ready_at is not None and (now or now_utc()) >= ready_at else None
    model, effort, read_timeout = signature
    if (state.get("model") or None) != (model or None):
        return "model"
    if (state.get("effort") or None) != (effort or None):
        return "effort"
    recorded = state.get("read_timeout_s")
    if recorded is None or read_timeout is None or abs(float(recorded) - float(read_timeout)) > 1e-6:
        return "read_timeout"
    last = _aware(state.get("checked_at"))
    if last is None or (now or now_utc()) - last >= timedelta(seconds=cooldown_s):
        return "cooldown"
    return None


def defer(conn: sqlite3.Connection, table: str, record_id: str, cause: Any, *, now: Optional[datetime] = None) -> str:
    """Hold a record whose check the machine could not finish, owed again after a wait that doubles with each deferral
    (DEFER_BASE_S, at most DEFER_MAX_S). Returns ``retry_at``."""
    ensure_tables(conn)
    moment = now or now_utc()
    with batched_writes(conn):
        found = conn.execute(f"SELECT deferrals FROM {DEFERRED_TABLE} WHERE record_table=? AND record_id=?",
                             (table, record_id)).fetchone()
        deferrals = int(found[0] or 0) + 1 if found else 1
        retry_at = (moment + timedelta(seconds=min(DEFER_MAX_S, DEFER_BASE_S * 2 ** min(deferrals - 1, 16)))).isoformat()
        conn.execute(
            f"INSERT INTO {DEFERRED_TABLE} (record_table, record_id, cause, deferrals, first_at, last_at, retry_at) "
            "VALUES (?, ?, ?, 1, ?, ?, ?) ON CONFLICT(record_table, record_id) DO UPDATE SET cause=excluded.cause, "
            "deferrals=deferrals + 1, last_at=excluded.last_at, retry_at=excluded.retry_at",
            (table, record_id, str(cause or "")[:120] or None, moment.isoformat(), moment.isoformat(), retry_at))
        commit_connection(conn)
    return retry_at


def undefer(conn: sqlite3.Connection, table: str, record_id: str) -> None:
    """A deferred record was checked and stored, or is no longer the lane's: it is no longer held."""
    if not _present(conn, DEFERRED_TABLE):
        return
    with batched_writes(conn):
        conn.execute(f"DELETE FROM {DEFERRED_TABLE} WHERE record_table=? AND record_id=?", (table, record_id))
        commit_connection(conn)


def deferred_count(conn: sqlite3.Connection) -> int:
    """How many records the lane holds for the machine (for the lane's status)."""
    if not _present(conn, DEFERRED_TABLE):
        return 0
    return int(conn.execute(f"SELECT COUNT(*) FROM {DEFERRED_TABLE}").fetchone()[0] or 0)


def recheck(conn: sqlite3.Connection, check: Dict[str, Any], attempt: int) -> Optional[str]:
    """Replace an ``unable`` row's result with a later check of the same record, in place: the row keeps its id, its
    week and its ``created_at`` (the week the record was first checked), and ``attempts`` becomes ``attempt``.
    Returns the check id, or None when the row is no longer the ``unable`` row with ``attempt - 1`` checks (another
    check got there first, or the owner labelled it)."""
    ensure_tables(conn)
    if check.get("verdict") not in VERDICTS or check.get("speaker_kind") not in ("owner", "contact"):
        raise TruthRequestError("invalid_check")
    if type(attempt) is not int or attempt < 2:  # how many is recheck_reason's to decide
        raise TruthRequestError("invalid_check")
    with batched_writes(conn):
        found = conn.execute(
            f"SELECT c.check_id FROM {CHECKS_TABLE} c WHERE c.record_table=? AND c.record_id=? AND c.verdict='unable' "
            f"AND c.attempts=? AND NOT EXISTS (SELECT 1 FROM {LABELS_TABLE} l WHERE l.check_id = c.check_id)",
            (check["record_table"], check["record_id"], attempt - 1)).fetchone()
        if found is None:
            return None
        reading_json, polarity, claim_key, said_at, shown, due_at = _reading_columns(check)
        conn.execute(
            f"UPDATE {CHECKS_TABLE} SET conversation_id=?, source=?, speaker_kind=?, category=?, claim_text=?, "
            "verdict=?, reason=?, cited_refs_json=?, effort=?, model=?, latency_ms=?, attempts=?, read_timeout_s=?, "
            "checked_at=?, engine_version=?, engine_sha16=?, contradicted=?, reading_json=COALESCE(?, reading_json), "
            "polarity=COALESCE(?, polarity), claim_key=COALESCE(?, claim_key), said_at=COALESCE(?, said_at), "
            "owner_labels_shown=?, due_at=COALESCE(?, due_at), trusted=? WHERE check_id=?",
            (check.get("conversation_id"), check["source"], check["speaker_kind"], check.get("category"),
             check.get("claim_text"), check["verdict"], check.get("reason"), json.dumps(check.get("cited_refs") or []),
             check.get("effort"), check.get("model"), check.get("latency_ms"), attempt, check.get("read_timeout_s"),
             now_utc().isoformat(), check.get("engine_version"), check.get("engine_sha16"),
             1 if check.get("contradicted") else None, reading_json, polarity, claim_key, said_at, shown, due_at,
             1 if check.get("trusted") else None, found[0]),
        )
        truth_audit.append(conn, str(found[0]), "attempt", now_utc().isoformat(), check=check)
        commit_connection(conn)
    return str(found[0])


def occurrence_refs(conn: sqlite3.Connection, claim_key: Optional[str], polarity: Optional[int], *,
                    own: Optional[str] = None) -> List[str]:
    """``table:id`` of the owner's other utterances of the same claim (same ``claim_key`` and polarity, not dismissed,
    not split off), newest first: the engine keeps them out of a non-view claim's evidence, so saying a thing again
    is counted on the card and never credited as a record of it. Empty without a key or a polarity, or on a node
    without the column."""
    if not claim_key or polarity not in (1, -1) or not _present(conn, CHECKS_TABLE) or "claim_key" not in _columns(conn, CHECKS_TABLE):
        return []
    dismissed, join = _dismissal_join(conn)
    rows = conn.execute(
        f"SELECT c.record_table, c.record_id FROM {CHECKS_TABLE} c{join} "
        f"WHERE COALESCE(c.group_override, c.claim_key) = ? AND c.polarity = ? AND c.speaker_kind = 'owner' "
        f"AND {dismissed} IS NULL ORDER BY COALESCE(c.said_at, c.created_at) DESC, c.check_id DESC LIMIT 200",
        (claim_key, int(polarity))).fetchall()
    refs = [f"{table}:{record_id}" for table, record_id in rows]
    return [ref for ref in refs if ref != own]


def split_claim(conn: sqlite3.Connection, check_id: Any) -> Dict[str, Any]:
    """The owner says this utterance is not the same claim as the card it was grouped with ("Not the same"): the row
    becomes its own group (``group_override`` = its check_id) and nothing else changes: its label, if any, and its
    ``verified_claim`` stay, and the card stays visible. Never a dismissal, which would delete the label."""
    check, _ = _claim_check(conn, check_id, None)
    ensure_tables(conn)
    with with_db_write():
        conn.execute(f"UPDATE {CHECKS_TABLE} SET group_override = check_id WHERE check_id = ?", (check["check_id"],))
        commit_connection(conn)
    return {"ok": True, "check_id": check["check_id"]}


def _claim_check(conn: sqlite3.Connection, check_id: Any, note: Any) -> Tuple[Dict[str, Any], Optional[str]]:
    """The labelable check a label or a dismissal names, and its cleaned note; refuses with a fixed code."""
    if not isinstance(check_id, str) or not check_id.strip() or len(check_id) > 64:
        raise TruthRequestError("invalid_truth_label")
    if note is not None and not isinstance(note, str):
        raise TruthRequestError("invalid_truth_label")
    note = " ".join((note or "").split())[:MAX_NOTE_CHARS] or None
    if not tables_present(conn):
        raise TruthRequestError("unknown_check")
    found = conn.execute(
        f"SELECT check_id, record_table, record_id, source, speaker_kind, claim_text, verdict, created_at "
        f"FROM {CHECKS_TABLE} WHERE check_id=?", (check_id.strip(),)).fetchone()
    if found is None:
        raise TruthRequestError("unknown_check")
    check = dict(zip(("check_id", "record_table", "record_id", "source", "speaker_kind", "claim_text", "verdict",
                      "created_at"), found))
    if not check["claim_text"] or check["verdict"] == "not_checkable":
        raise TruthRequestError("not_a_claim")
    return check, note


def label_claim(conn: sqlite3.Connection, check_id: Any, label: Any, note: Any = None,
                evidence_ok: Any = None) -> Dict[str, Any]:
    """The owner's label of one claim, and its ``verified_claim`` object, in one gated commit. A second submit
    replaces both (the label keeps its id); a label replaces a dismissal of the same claim. ``evidence_ok``: whether
    the cited evidence shows the claim (a backed card's second question), or None."""
    if label not in LABELS or evidence_ok not in (None, True, False):
        raise TruthRequestError("invalid_truth_label")
    check, note = _claim_check(conn, check_id, note)
    ensure_tables(conn)
    record = load_record(conn, check["record_table"], check["record_id"])
    valid_from = (with_offset(record["at"]) if record else None) or check["created_at"]
    now = now_utc().isoformat()
    payload = {"claim": check["claim_text"], "label": label, "note": note, "speaker_kind": check["speaker_kind"],
               "source": check["source"], "check_id": check["check_id"], "disclosure": "owner_only"}
    refs = [{"table": check["record_table"], "record_id": check["record_id"]}]
    key = f"truth_check:{check['check_id']}"
    with batched_writes(conn):
        existing = conn.execute(f"SELECT label_id, label FROM {LABELS_TABLE} WHERE check_id=?", (check["check_id"],)).fetchone()
        label_id = str(existing[0]) if existing else uuid.uuid4().hex
        conn.execute(
            f"INSERT INTO {LABELS_TABLE} (label_id, check_id, label, note, labelled_at, evidence_ok) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(check_id) DO UPDATE SET label=excluded.label, note=excluded.note, labelled_at=excluded.labelled_at, "
            "evidence_ok=excluded.evidence_ok",
            (label_id, check["check_id"], label, note, now, None if evidence_ok is None else int(evidence_ok)),
        )
        conn.execute(f"DELETE FROM {DISMISSALS_TABLE} WHERE check_id=?", (check["check_id"],))
        _write_verified_claim(conn, key, payload, LABEL_CONFIDENCE[label], refs, valid_from, now)
        truth_audit.append(conn, check["check_id"], "label", now, previous_label=existing[1] if existing else None,
                           label=label, evidence_ok=evidence_ok)
        commit_connection(conn)
    return {"ok": True, "label_id": label_id}


def dismiss_claim(conn: sqlite3.Connection, check_id: Any, reason: Any, note: Any = None) -> Dict[str, Any]:
    """The owner says a card should not have been a claim at all, with one reason from :data:`DISMISS_REASONS`. Replaces
    a label of the same claim and removes its ``verified_claim`` object (a dismissed claim is no judgement of the
    owner's); a second dismissal replaces the first (it keeps its id)."""
    if reason not in DISMISS_REASONS:
        raise TruthRequestError("invalid_truth_label")
    check, note = _claim_check(conn, check_id, note)
    ensure_tables(conn)
    now = now_utc().isoformat()
    with batched_writes(conn):
        existing = conn.execute(f"SELECT dismissal_id FROM {DISMISSALS_TABLE} WHERE check_id=?", (check["check_id"],)).fetchone()
        dismissal_id = str(existing[0]) if existing else uuid.uuid4().hex
        conn.execute(
            f"INSERT INTO {DISMISSALS_TABLE} (dismissal_id, check_id, reason, note, dismissed_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(check_id) DO UPDATE SET reason=excluded.reason, note=excluded.note, dismissed_at=excluded.dismissed_at",
            (dismissal_id, check["check_id"], reason, note, now),
        )
        prior = conn.execute(f"SELECT label FROM {LABELS_TABLE} WHERE check_id=?", (check["check_id"],)).fetchone()
        truth_audit.append(conn, check["check_id"], "dismiss", now, previous_label=prior[0] if prior else None, reason=reason)
        conn.execute(f"DELETE FROM {LABELS_TABLE} WHERE check_id=?", (check["check_id"],))
        conn.execute("DELETE FROM signal_objects WHERE object_type=? AND object_key=?",
                     (OBJECT_TYPE, f"truth_check:{check['check_id']}"))
        commit_connection(conn)
    return {"ok": True, "dismissal_id": dismissal_id}


def skip_claim(conn: sqlite3.Connection, check_id: Any, reason: Any = None, evidence_opened: Any = None) -> Dict[str, Any]:
    """The owner skipped a card, optionally saying why (:data:`SKIP_REASONS`). Appends one row; the card stays on the
    list and nothing else changes."""
    if (reason is not None and reason not in SKIP_REASONS) or evidence_opened not in (None, True, False):
        raise TruthRequestError("invalid_truth_label")
    check, _ = _claim_check(conn, check_id, None)
    ensure_tables(conn)
    skip_id = uuid.uuid4().hex
    with batched_writes(conn):
        conn.execute(f"INSERT INTO {SKIPS_TABLE} (skip_id, check_id, reason, evidence_opened, skipped_at) VALUES (?, ?, ?, ?, ?)",
                     (skip_id, check["check_id"], reason, None if evidence_opened is None else int(evidence_opened),
                      now_utc().isoformat()))
        truth_audit.append(conn, check["check_id"], "skip", now_utc().isoformat(), reason=reason, evidence_opened=evidence_opened)
        commit_connection(conn)
    return {"ok": True, "skip_id": skip_id}


def count_lane(conn: sqlite3.Connection, counts: Dict[str, Dict[str, int]], when: Optional[datetime] = None) -> None:
    """Add one batch's counts (``{source: {count: n}}``, names from :data:`LANE_COUNTS`) to today's rows."""
    rows = [(source, {k: int(v) for k, v in c.items() if k in LANE_COUNTS and v}) for source, c in counts.items()]
    rows = [(source, c) for source, c in rows if c]
    if not rows:
        return
    day = (when or now_utc()).astimezone().date().isoformat()
    ensure_tables(conn)
    with with_db_write():
        for source, c in rows:
            cols = sorted(c)
            conn.execute(
                f"INSERT INTO {LANE_DAILY_TABLE} (day, source, {', '.join(cols)}) VALUES (?, ?, {', '.join('?' for _ in cols)}) "
                f"ON CONFLICT(day, source) DO UPDATE SET {', '.join(f'{k} = {k} + excluded.{k}' for k in cols)}",
                (day, str(source)[:40], *[c[k] for k in cols]))
        commit_connection(conn)


#: What a failed local sync's stored error says, as a closed category (the error text itself never leaves the node's
#: job table): the first matching phrase wins.
_SYNC_FAILURES = (("full_disk_access", ("operation not permitted", "full disk access")), ("disk_floor", ("disk space",)),
                  ("source_missing", ("no such file", "not found")))


def sources_health(conn: sqlite3.Connection) -> Dict[str, Any]:
    """The synced truth sources' last sync, read from the job table: when it last ran, whether it succeeded, when it
    last succeeded, and a failure category. Journal and transcripts arrive through other doors and are not listed."""
    out: Dict[str, Any] = {}
    if not _present(conn, "pipeline_jobs"):
        return out
    for source in ("imessage", "signal"):
        rows = conn.execute(
            "SELECT status, updated_at, detail_json FROM pipeline_jobs WHERE kind = 'local_sync' "
            "AND json_extract(payload_json, '$.source_id') = ? AND status IN ('done', 'failed') "
            "ORDER BY updated_at DESC LIMIT 50", (source,)).fetchall()
        if not rows:
            continue
        status, at, detail = rows[0]
        ok_at = next((r[1] for r in rows if r[0] == "done"), None)
        failure = None
        if status == "failed":
            text = str(detail or "").lower()
            failure = next((name for name, phrases in _SYNC_FAILURES if any(p in text for p in phrases)), "other")
        out[source] = {"last_sync_at": at, "last_sync_ok": status == "done", "last_ok_at": ok_at, "failure": failure}
    return out


def _write_verified_claim(conn: sqlite3.Connection, key: str, payload: Dict[str, Any], confidence: float,
                          refs: List[Dict[str, Any]], valid_from: str, now: str) -> None:
    """Inside the caller's gate. Direct SQL, as FactStore writes facts: the memory dimension's definition lists the
    types its derivation produces, and this one is the owner's own judgement, not a derived type."""
    found = conn.execute(
        "SELECT object_id FROM signal_objects WHERE signal_dimension=? AND object_type=? AND object_key=? "
        "AND valid_to IS NULL", (OBJECT_DIMENSION, OBJECT_TYPE, key)).fetchone()
    if found:
        conn.execute("UPDATE signal_objects SET payload_json=?, confidence=?, source_refs_json=?, valid_from=?, "
                     "updated_at=? WHERE object_id=?",
                     (json.dumps(payload), confidence, json.dumps(refs), valid_from, now, found[0]))
        return
    conn.execute(
        "INSERT INTO signal_objects (object_id, signal_dimension, object_type, object_key, payload_json, confidence, "
        "source_refs_json, valid_from, valid_to, extractor_version, created_at, updated_at, created_by) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, 'owner')",
        (str(uuid.uuid4()), OBJECT_DIMENSION, OBJECT_TYPE, key, json.dumps(payload), confidence, json.dumps(refs),
         valid_from, EXTRACTOR_VERSION, now, now),
    )


def _gone_from(conn: sqlite3.Connection, table: str) -> str:
    """The SQL clause that keeps only checks whose record is no longer in ``table`` (every check, when the table itself
    is absent)."""
    id_column = CHECKED_TABLES[table][0]
    return "" if not _present(conn, table) else (
        f" AND NOT EXISTS (SELECT 1 FROM {table} m WHERE m.{id_column} = c.record_id)")


def _forget_deferred(conn: sqlite3.Connection) -> None:
    """Drop the deferrals of records no longer in their table: a removed record is not owed a check."""
    if not _present(conn, DEFERRED_TABLE):
        return
    with batched_writes(conn):
        for table, (id_column, _, _) in CHECKED_TABLES.items():
            gone = (f" AND NOT EXISTS (SELECT 1 FROM {table} m WHERE m.{id_column} = d.record_id)"
                    if _present(conn, table) else "")
            conn.execute(f"DELETE FROM {DEFERRED_TABLE} WHERE rowid IN (SELECT d.rowid FROM {DEFERRED_TABLE} d "
                         f"WHERE d.record_table = ?{gone})", (table,))
        commit_connection(conn)


def forget_records(conn: sqlite3.Connection, records: Optional[Iterable[Any]] = None) -> int:
    """Delete the checks of removed records, with their labels, dismissals, skips and ``verified_claim`` objects: a
    claim read out of a record does not outlive it. Returns the number of checks removed.

    ``records`` (the owner's "remove this" flow) names records as ``(record_table, record_id)`` pairs, or as bare ids
    when the caller knows only those. A check is keyed on both: record ids are unique within a table, not across the
    checked tables. A bare id that one checked table's rows carry names that check; a bare id two tables' rows carry
    (a collision) names only the checks whose record is actually gone from its own table (until 27 Oct 2026 a bare id
    removed every check carrying it, whichever table the record lived in). Without ``records`` (a source scrub), every
    check whose record is no longer in its table."""
    if not tables_present(conn):
        return 0
    gone: List[str] = []
    if records is not None:
        pairs: set = set()
        bare: set = set()
        for item in records:
            if isinstance(item, (tuple, list)) and len(item) == 2:
                if str(item[0]) in CHECKED_TABLES and str(item[1]).strip():
                    pairs.add((str(item[0]), str(item[1])))
            elif str(item).strip():
                bare.add(str(item))
        for table in CHECKED_TABLES:
            ids = sorted({record_id for t, record_id in pairs if t == table})
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                gone += [str(r[0]) for r in conn.execute(
                    f"SELECT c.check_id FROM {CHECKS_TABLE} c WHERE c.record_table = ? "
                    f"AND c.record_id IN ({','.join('?' for _ in chunk)})", (table, *chunk))]
        ids = sorted(bare)
        carrying: Dict[str, List[Tuple[str, str, bool]]] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            for table in CHECKED_TABLES:
                present = _present(conn, table)
                id_column = CHECKED_TABLES[table][0]
                exists = f"EXISTS (SELECT 1 FROM {table} m WHERE m.{id_column} = c.record_id)" if present else "0"
                for check_id, record_id, still_there in conn.execute(
                        f"SELECT c.check_id, c.record_id, {exists} FROM {CHECKS_TABLE} c WHERE c.record_table = ? "
                        f"AND c.record_id IN ({','.join('?' for _ in chunk)})", (table, *chunk)):
                    carrying.setdefault(str(record_id), []).append((str(check_id), table, bool(still_there)))
        for found in carrying.values():
            if len(found) == 1:
                gone.append(found[0][0])
            else:
                gone += [check_id for check_id, _, still_there in found if not still_there]
        gone = sorted(set(gone))
    else:
        for table in CHECKED_TABLES:
            gone += [str(r[0]) for r in conn.execute(
                f"SELECT c.check_id FROM {CHECKS_TABLE} c WHERE c.record_table = ?{_gone_from(conn, table)}", (table,))]
    _forget_deferred(conn)
    if not gone:
        return 0
    with batched_writes(conn):
        for start in range(0, len(gone), 500):
            chunk = gone[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            truth_audit.forget(conn, chunk)
            conn.execute(f"DELETE FROM {LABELS_TABLE} WHERE check_id IN ({marks})", chunk)
            for side_table in (DISMISSALS_TABLE, SKIPS_TABLE):
                if _present(conn, side_table):
                    conn.execute(f"DELETE FROM {side_table} WHERE check_id IN ({marks})", chunk)
            conn.execute(f"DELETE FROM {CHECKS_TABLE} WHERE check_id IN ({marks})", chunk)
            conn.execute(f"DELETE FROM signal_objects WHERE object_type = ? AND object_key IN ({marks})",
                         [OBJECT_TYPE, *(f"truth_check:{c}" for c in chunk)])
        commit_connection(conn)
    return len(gone)


# --- the owner's reads ----------------------------------------------------------------------------------------------
def recent_weeks(weeks: int, when: Optional[datetime] = None) -> List[str]:
    """This ISO week and the ``weeks - 1`` before it, newest first."""
    start = when or now_utc()
    out: List[str] = []
    for i in range(weeks):
        week = iso_week(start - timedelta(days=7 * i))
        if week not in out:
            out.append(week)
    return out


def _empty_week(week: str) -> Dict[str, Any]:
    from ..config.truth_inbound import SOURCES

    return {"week": week, "checked": 0, "backed": 0, "nothing_found": 0, "unable": 0, "not_a_claim": 0,
            "rechecked": 0, "attempts_exhausted": 0,
            "by_source": {s: 0 for s in SOURCES}, "by_category": {}, "labelled": 0, "dismissed": 0, "skipped": 0, "contradicted": 0, "to_confirm": 0,
            "lane": {k: 0 for k in LANE_COUNTS},
            "agreement": {"backed_true": 0, "backed_false": 0, "nothing_true": 0}, "latency_ms_p50": None,
            # increment B: the owner's repeated statements as groups (claim_key + polarity), counts only
            "groups": 0, "grouped": 0, "restated_distribution": {}, "distinct_days_distribution": {},
            "opposite_polarity_pairs": 0, "splits": 0,
            # increment C: the owner's plans; a waiting placeholder is counted here and never as unable or to confirm
            "plans": {"waiting": 0, "kept": 0, "nothing_by_due": 0, "answered": 0}}


def weekly_stats(conn: sqlite3.Connection, weeks: int = 1, *, when: Optional[datetime] = None) -> Dict[str, Any]:
    """Counts per ISO week, newest first. Aggregates only: no claim text, no record id, no name. A row counts in the
    week its record was first checked; ``rechecked`` is how many of that week's rows were checked more than once, and
    ``attempts_exhausted`` how many are still ``unable`` after the last check allowed (:data:`MAX_ATTEMPTS`). Reads a
    table an earlier build created as it is (the CLI's connection is read-only)."""
    if type(weeks) is not int or not 1 <= weeks <= MAX_WEEKS:
        raise TruthRequestError("invalid_truth_request")
    names = recent_weeks(weeks, when)
    out = {week: _empty_week(week) for week in names}
    if tables_present(conn):
        attempts = "COALESCE(c.attempts, 1)" if "attempts" in _columns(conn, CHECKS_TABLE) else "1"
        dismissed, join = _dismissal_join(conn)
        skipped = (f"EXISTS (SELECT 1 FROM {SKIPS_TABLE} s WHERE s.check_id = c.check_id)"
                   if _present(conn, SKIPS_TABLE) else "0")
        have = set(_columns(conn, CHECKS_TABLE))
        against = "COALESCE(c.contradicted, 0)" if "contradicted" in have else "0"
        kind = "json_extract(c.reading_json, '$.claims[0].type')" if "reading_json" in have else "NULL"
        rows = conn.execute(
            f"SELECT c.week, c.source, c.category, c.verdict, c.latency_ms, c.model IS NOT NULL, "
            f"c.claim_text IS NOT NULL, l.label, {attempts}, {dismissed}, c.speaker_kind, {skipped}, {against}, c.reason, {kind} "
            f"FROM {CHECKS_TABLE} c LEFT JOIN {LABELS_TABLE} l ON l.check_id = c.check_id{join} "
            f"WHERE c.week IN ({','.join('?' for _ in names)})", names).fetchall()
        latencies: Dict[str, List[float]] = {week: [] for week in names}
        for (week, source, category, verdict, latency, modelled, has_claim, label, tries, reason, speaker, was_skipped, was_against,
             why, kind_of) in rows:
            entry = out[week]
            entry["checked"] += 1
            if tries > 1:
                entry["rechecked"] += 1
            waiting = str(why or "").startswith(WAITING)
            if kind_of == "intention" or waiting:
                plan = ("waiting" if waiting else "answered" if label else "kept" if verdict == "supported" else "nothing_by_due")
                entry["plans"][plan] += 1
            if waiting:  # a plan not yet due is neither unable nor a card to confirm; no model answered it
                if source in entry["by_source"]:
                    entry["by_source"][source] += 1
                if category:
                    entry["by_category"][category] = entry["by_category"].get(category, 0) + 1
                continue
            if verdict == "unable" and tries >= MAX_ATTEMPTS:
                entry["attempts_exhausted"] += 1
            key = {"supported": "backed", "no_evidence": "nothing_found", "unable": "unable",
                   "not_checkable": "not_a_claim"}.get(verdict)
            if why == "partial_support":
                entry["partially_supported"] = entry.get("partially_supported", 0) + 1
            elif key:
                entry[key] += 1
            entry["skipped"] += int(bool(was_skipped))  # cards skipped at least once, whatever happened after
            entry["contradicted"] += int(bool(was_against))
            if source in entry["by_source"]:
                entry["by_source"][source] += 1
            if category:
                entry["by_category"][category] = entry["by_category"].get(category, 0) + 1
            if label:
                entry["labelled"] += 1
                if verdict == "supported" and label in ("true", "false"):
                    entry["agreement"]["backed_" + label] += 1
                elif verdict == "no_evidence" and why != "partial_support" and label == "true":
                    entry["agreement"]["nothing_true"] += 1
            elif reason:
                entry["dismissed"] += 1
            elif has_claim and verdict != "not_checkable" and speaker == "owner":  # what the cards show by default
                entry["to_confirm"] += 1
            if modelled and latency is not None:
                latencies[week].append(float(latency))
        for week, values in latencies.items():
            if values:
                out[week]["latency_ms_p50"] = round(statistics.median(values), 1)
        _group_counts(conn, out, names)
    if _present(conn, LANE_DAILY_TABLE):
        for day, *values in conn.execute(f"SELECT day, {', '.join(LANE_COUNTS)} FROM {LANE_DAILY_TABLE}").fetchall():
            try:
                week = iso_week(datetime.fromisoformat(str(day)).replace(hour=12).astimezone())
            except ValueError:
                continue
            if week in out:
                for key, value in zip(LANE_COUNTS, values):
                    out[week]["lane"][key] += int(value or 0)
    return {"weeks": [out[week] for week in names], "sources": sources_health(conn)}


def _group_rows(conn: sqlite3.Connection) -> Dict[Tuple[str, int], Dict[str, Any]]:
    """Every group of the owner's claims (``COALESCE(group_override, claim_key)``, polarity) over the live, undismissed
    rows: how often it was said, on how many distinct local days, first and last. A row with no key or no polarity
    (stored before increment B, or read with READ_POLARITY off) is in no group here: it is its own card."""
    if "claim_key" not in _columns(conn, CHECKS_TABLE):
        return {}
    dismissed, join = _dismissal_join(conn)
    rows = conn.execute(
        f"SELECT COALESCE(c.group_override, c.claim_key), c.polarity, COUNT(*), COUNT(DISTINCT substr(c.said_at, 1, 10)), "
        f"MIN(COALESCE(c.said_at, c.created_at)), MAX(COALESCE(c.said_at, c.created_at)), c.claim_key, "
        f"SUM(c.group_override IS NOT NULL) FROM {CHECKS_TABLE} c{join} "
        f"WHERE c.claim_key IS NOT NULL AND c.polarity IS NOT NULL AND c.speaker_kind = 'owner' AND c.claim_text IS NOT NULL "
        f"AND c.verdict != 'not_checkable' AND {dismissed} IS NULL GROUP BY 1, 2").fetchall()
    return {(str(key), int(polarity)): {"count": int(n), "distinct_days": max(1, int(days or 0)), "first": first, "last": last,
                                        "claim_key": claim_key, "split": bool(splits)}
            for key, polarity, n, days, first, last, claim_key, splits in rows}


def _group_counts(conn: sqlite3.Connection, out: Dict[str, Dict[str, Any]], weeks: List[str]) -> None:
    """Increment B's counts per week, aggregates only: ``groups`` (distinct groups among the week's claim rows),
    ``grouped`` (the week's rows beyond the first of their group), ``restated_distribution`` and
    ``distinct_days_distribution`` (over those groups, counting every live row of each, as ``{count: groups}``),
    ``opposite_polarity_pairs`` (claim keys among them said with both polarities, anywhere) and ``splits`` (the week's
    rows the owner split off)."""
    groups = _group_rows(conn)
    if "claim_key" not in _columns(conn, CHECKS_TABLE):
        return
    both = {}
    for (key, polarity), group in groups.items():
        both.setdefault(group["claim_key"], set()).add(polarity)
    rows = conn.execute(
        f"SELECT c.week, c.check_id, COALESCE(c.group_override, c.claim_key), c.polarity, c.group_override IS NOT NULL "
        f"FROM {CHECKS_TABLE} c WHERE c.week IN ({','.join('?' for _ in weeks)}) AND c.speaker_kind = 'owner' "
        f"AND c.claim_text IS NOT NULL AND c.verdict != 'not_checkable'", weeks).fetchall()
    seen: Dict[str, set] = {week: set() for week in weeks}
    for week, check_id, key, polarity, split in rows:
        entry = out[week]
        entry["splits"] += int(bool(split))
        # a row with no key or no polarity is its own group, as in the cards; it can never be "grouped"
        group = (str(key), int(polarity)) if key is not None and polarity is not None else ("row", str(check_id))
        if group in seen[week]:
            entry["grouped"] += 1
            continue
        seen[week].add(group)
    for week, found in seen.items():
        entry = out[week]
        entry["groups"] = len(found)
        for group in found:
            info = groups.get(group)
            count, days = (str(info["count"]), str(info["distinct_days"])) if info else ("1", "1")
            entry["restated_distribution"][count] = entry["restated_distribution"].get(count, 0) + 1
            entry["distinct_days_distribution"][days] = entry["distinct_days_distribution"].get(days, 0) + 1
        keys = {groups[g]["claim_key"] for g in found if g in groups}
        entry["opposite_polarity_pairs"] = sum(1 for k in keys if len(both.get(k, ())) == 2)


def _dismissal_join(conn: sqlite3.Connection) -> Tuple[str, str]:
    """The dismissal reason column and its join, or NULL on a node whose tables predate dismissals (a read never
    creates a table)."""
    if _present(conn, DISMISSALS_TABLE):
        return "d.reason", f" LEFT JOIN {DISMISSALS_TABLE} d ON d.check_id = c.check_id"
    return "NULL", ""


def claim_cards(conn: sqlite3.Connection, limit: int = 20, unlabelled_only: bool = True,
                speakers: str = "owner") -> Dict[str, Any]:
    """The claims the lane found, newest check first, for the owner to label in the app: one card per GROUP of the
    owner's utterances of one claim (``COALESCE(group_override, claim_key)`` and polarity; a row with no key or no
    polarity is its own group, so a node with READ_POLARITY off sees one card per check as before). The card is the
    group's newest utterance whose record still exists, with the others' ids in ``check_ids`` and ``restated`` (how
    often the claim was said, on how many distinct local days, first and last). A cited record that is gone is left
    out of its card. ``unlabelled_only``: neither labelled nor dismissed (a group whose every row the owner answered is
    gone from the list). ``speakers``: ``owner`` (the default: the owner's own claims) or ``all``. Each card carries
    what was said (``said``: the record's own text) beside the claim the reader took from it (``claim_text``)."""
    if (type(limit) is not int or not 1 <= limit <= MAX_CARDS or type(unlabelled_only) is not bool
            or speakers not in CARD_SPEAKERS):
        raise TruthRequestError("invalid_truth_request")
    if not tables_present(conn):
        return {"cards": []}
    dismissed, join = _dismissal_join(conn)
    have = set(_columns(conn, CHECKS_TABLE))
    col = lambda name: f"c.{name}" if name in have else "NULL"  # noqa: E731
    evidence_ok = "l.evidence_ok" if "evidence_ok" in _columns(conn, LABELS_TABLE) else "NULL"
    where = f" AND l.check_id IS NULL AND {dismissed} IS NULL" if unlabelled_only else ""
    if speakers == "owner":
        where += " AND c.speaker_kind = 'owner'"
    rows = conn.execute(
        f"SELECT c.check_id, c.record_table, c.record_id, c.source, c.category, c.claim_text, c.verdict, "
        f"c.cited_refs_json, c.latency_ms, l.label, l.note, {evidence_ok}, {dismissed}, {col('contradicted')}, "
        f"COALESCE({col('group_override')}, {col('claim_key')}), {col('polarity')}, {col('reading_json')}, "
        f"c.reason, {col('due_at')}, {col('trusted')}, COALESCE({col('said_at')}, c.created_at) FROM {CHECKS_TABLE} c "
        f"LEFT JOIN {LABELS_TABLE} l ON l.check_id = c.check_id{join} "
        f"WHERE c.claim_text IS NOT NULL AND c.verdict != 'not_checkable'{where}").fetchall()
    # Newest utterance first (the record's own time; the check's time for a row stored without one), read by the one
    # time rule rather than compared as text, since said_at carries the local offset and created_at is UTC.
    floor = datetime.min.replace(tzinfo=timezone.utc)
    rows.sort(key=lambda r: (instant(r[-1]) or floor, str(r[0])), reverse=True)
    groups = _group_rows(conn) if "claim_key" in have else {}
    names: Dict[str, Optional[str]] = {}
    cards: List[Dict[str, Any]] = []
    faces: Dict[Any, Dict[str, Any]] = {}  # group -> its card, once one row of it has a live record
    for (check_id, table, record_id, source, category, claim_text, verdict, refs_json, latency, label, note, ok,
         reason, against, key, polarity, reading_json, why, due_at, trusted, _when) in rows:
        group = (str(key), int(polarity)) if key is not None and polarity is not None else ("row", check_id)
        face = faces.get(group)
        if face is not None:
            face["check_ids"].append(check_id)
            continue
        if len(cards) >= limit:
            continue  # a later row of a group already shown still joins its card above; a new group is past the limit
        record = load_record(conn, table, record_id, names)
        if record is None:
            continue
        kind = None
        if reading_json:
            try:
                kind = ((json.loads(reading_json).get("claims") or [{}])[0] or {}).get("type")
            except (ValueError, AttributeError, IndexError):
                kind = None
        info = groups.get(group)
        said_at = with_offset(record["at"])
        card = {
            "check_id": check_id, "speaker": speaker_for_card(record), "speaker_is_owner": bool(record["owner"]),
            "source": source, "date": said_at,
            "said": " ".join(record["text"].split())[:STATEMENT_CHARS], "claim_text": claim_text, "category": category,
            "verdict": verdict, "cited": list(_cited(conn, refs_json, claim_text)), "latency_ms": latency, "label": label,
            "note": note, "evidence_ok": None if ok is None else bool(ok),
            "relevance": "dismissed" if reason else ("relevant" if label else None), "dismiss_reason": reason,
            "contradicted": bool(against), "trusted": bool(trusted),
            "polarity": int(polarity) if polarity is not None else None, "kind": kind, "check_ids": [],
            "restated": ({"count": info["count"], "distinct_days": info["distinct_days"], "first": info["first"], "last": info["last"]}
                         if info else {"count": 1, "distinct_days": 1, "first": said_at, "last": said_at}),
            # a plan: when its window closes, and where it stands (computed at read, never stored): waiting for its
            # due moment; kept (the due check showed it); answered (the owner said); or nothing found by then
            "due_at": due_at,
            "plan": (("waiting" if str(why or "").startswith(WAITING) else "answered" if label else
                      "kept" if verdict == "supported" else "nothing_by_due") if (kind == "intention" or str(why or "").startswith(WAITING)) else None),
        }
        if why == "partial_support":
            card["partially_supported"] = True
        elif why == "context_only":
            card["context_only"] = True
        faces[group] = card
        cards.append(card)
    return {"cards": cards}


def _preview(text: str, claim: str) -> str:
    """Prefer a passage containing the claim terms to an unrelated opening paragraph."""
    from .verify_v2 import claim_words

    text = " ".join(text.split())
    if len(text) <= SNIPPET_CHARS:
        return text
    words = [word.lower() for word in claim_words(claim) if word.lower() != "owner"]
    def score(start):
        segment = text[start:start + SNIPPET_CHARS].lower()
        return sum(word in segment for word in words)
    start = max(range(0, len(text), SNIPPET_CHARS // 2), key=score) if words else 0
    return text[start:start + SNIPPET_CHARS]


def _cited(conn: sqlite3.Connection, refs_json: Any, claim: str = "") -> Iterable[Dict[str, Any]]:
    try:
        refs = json.loads(refs_json or "[]")
    except ValueError:
        return
    for ref in refs if isinstance(refs, list) else []:
        if not isinstance(ref, dict) or not ref.get("table") or not ref.get("record_id"):
            continue
        found = _cited_text(conn, str(ref["table"]), str(ref["record_id"]))
        if found is None:
            continue
        yield {"source": found["source"], "date": ref.get("date"), "role": ref.get("role"),
               "snippet": _preview(found["text"], claim)}


# --- the owner's own word on a claim they typed (the claim box, owner's decision of 5 Nov 2026) ----------------------
# A claim the owner types into the home claim box, marked true, partly or false with an optional note ("true, but
# only for the summer"), is the owner's own judgement of their own statement: one ``verified_claim`` object, as a
# Calibrate card's label writes, keyed by the normalised statement so a second mark replaces the first, with no
# source record (``source: "claim_box"``, ``speaker_kind: "owner"``, no refs) and ``disclosure: owner_only`` like
# every label (DR-49: never a shareable fact, never read by a share path, never indexed for search). Unlike a card's
# label it is MEANT to answer the next check of the same claim (``verify.verify_claim``): the owner marked it so that
# their Topos answers that way. The 27 Oct rule that Calibrate card labels never feed back (``verify_v2.LABELS_AS_
# EVIDENCE``) is untouched: those labels grade the lane; these are the owner's declarations.
OWN_CLAIM_SOURCE = "claim_box"
OWN_CLAIM_KEY_PREFIX = "own_claim:"
#: The most of the owner's own marks one check reads beside retrieval (``verify_claim``), newest first.
OWN_CLAIM_LABELS_READ = 500


def normalize_claim(statement: Any) -> str:
    """The statement as the key sees it: one case, one space, no quote marks or trailing stops, curly apostrophes
    straight. "I moved to Denver in 2021." and "i moved to denver in 2021" are one claim."""
    text = " ".join(str(statement or "").replace("\u2019", "'").replace("\u2018", "'").split()).lower()
    text = text.strip("\"'\u201c\u201d ")
    return text.rstrip(".!? ").strip()


def own_claim_key(statement: Any) -> str:
    import hashlib

    return OWN_CLAIM_KEY_PREFIX + hashlib.sha256(normalize_claim(statement).encode("utf-8")).hexdigest()[:40]


def _own_claim_statement(statement: Any) -> str:
    if not isinstance(statement, str):
        raise TruthRequestError("invalid_truth_label")
    cleaned = " ".join(statement.split())
    if not normalize_claim(cleaned) or len(cleaned) > STATEMENT_CHARS:
        raise TruthRequestError("invalid_truth_label")
    return cleaned


def _own_claim_note(note: Any) -> Optional[str]:
    if note is not None and not isinstance(note, str):
        raise TruthRequestError("invalid_truth_label")
    return " ".join((note or "").split())[:MAX_NOTE_CHARS] or None


def label_own_claim(conn: sqlite3.Connection, statement: Any, label: Any, note: Any = None) -> Dict[str, Any]:
    """The owner's mark on a claim they typed: one ``verified_claim`` object keyed by the normalised statement, so a
    second mark of the same claim (in any spelling of case, spaces or final stop) replaces the first. Fixed codes."""
    if label not in LABELS:
        raise TruthRequestError("invalid_truth_label")
    claim = _own_claim_statement(statement)
    note = _own_claim_note(note)
    now = now_utc().isoformat()
    payload = {"claim": claim, "label": label, "note": note, "speaker_kind": "owner", "source": OWN_CLAIM_SOURCE,
               "disclosure": "owner_only"}
    with with_db_write():
        _write_verified_claim(conn, own_claim_key(claim), payload, LABEL_CONFIDENCE[label], [], now, now)
        commit_connection(conn)
    return {"ok": True, "label": label, "note": note, "labelled_at": now}


def clear_own_claim_label(conn: sqlite3.Connection, statement: Any) -> Dict[str, Any]:
    """Removes the owner's mark on a claim, as a dismissal removes a card's; nothing else changes."""
    claim = _own_claim_statement(statement)
    with with_db_write():
        conn.execute("DELETE FROM signal_objects WHERE object_type=? AND object_key=? AND created_by='owner'",
                     (OBJECT_TYPE, own_claim_key(claim)))
        commit_connection(conn)
    return {"ok": True, "label": None, "note": None, "labelled_at": None}


def own_claim_label(conn: sqlite3.Connection, statement: Any) -> Dict[str, Any]:
    """The owner's current mark on a claim, or ``label: None``. A read: no table is created, no gate is taken."""
    claim = _own_claim_statement(statement)
    try:
        row = conn.execute(
            "SELECT payload_json, COALESCE(updated_at, created_at) FROM signal_objects WHERE object_type=? "
            "AND object_key=? AND valid_to IS NULL AND created_by='owner'", (OBJECT_TYPE, own_claim_key(claim))).fetchone()
    except sqlite3.OperationalError:
        row = None
    if row is None:
        return {"label": None, "note": None, "labelled_at": None}
    payload = json.loads(row[0] or "{}")
    return {"label": payload.get("label"), "note": payload.get("note"), "labelled_at": row[1]}


def own_claim_labels(conn: sqlite3.Connection, limit: int = OWN_CLAIM_LABELS_READ) -> List[Dict[str, Any]]:
    """Every open mark the owner made in the claim box, newest first: ``{key, claim, label, note, labelled_at}``.
    Only the owner's own (``created_by = 'owner'``, the claim-box key), never a card's label; none on a node without
    the table."""
    try:
        rows = conn.execute(
            "SELECT object_key, payload_json, COALESCE(updated_at, created_at) FROM signal_objects "
            "WHERE object_type=? AND valid_to IS NULL AND created_by='owner' AND object_key LIKE ? "
            "ORDER BY COALESCE(updated_at, created_at) DESC LIMIT ?",
            (OBJECT_TYPE, OWN_CLAIM_KEY_PREFIX + "%", int(limit))).fetchall()
    except sqlite3.OperationalError:
        return []
    out = []
    for key, payload_json, at in rows:
        payload = json.loads(payload_json or "{}")
        if payload.get("label") in LABELS and payload.get("claim"):
            out.append({"key": key, "claim": str(payload["claim"]), "label": payload["label"],
                        "note": payload.get("note"), "labelled_at": at})
    return out
