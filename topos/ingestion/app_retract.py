"""An app takes back records it wrote: ``app_ingest``'s ``retract`` list.

An app that writes a preview first and the finished record later under other ids (a transcript sent line by line
while recording, then as speaker turns after Stop) had no way to remove the preview, so the owner's node kept both.
``retract`` names ids the app sent earlier; each is removed as the owner's own Data Explorer delete removes a row
with its full lineage (``data_explorer_row_delete``, scope ``full_lineage``): the canonical row, the raw copy kept
for reprocessing, and what was derived from it (embeddings, timeline, triage, ...).

What an app can reach is exactly what it could overwrite, and nothing else:

* only rows of the source the write names (the app's own installed source), matched on the id the app itself sent
  (``source_record_id``), and only in the dataset the write is for where the table records one;
* only leaf rows (a message, an event, an entry): a conversation, contact or transcript parent is never removed
  this way, so retracting every line of a conversation leaves the conversation itself;
* never a row the owner holds unless the writer is an owner writer, the rule that already refuses a rewrite
  (``canonical_store._owner_holds_row``): a grantee's app cannot take back the owner's speech.

An id with no row is reported as missing, not as an error: a retract is idempotent, and an app may name ids it is
not sure it sent. What the app is told is counts only; which rows went, and what was derived from them, stays in
the owner's log (DR-29).
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Sequence

logger = logging.getLogger(__name__)

#: At most this many ids in one write: a retract deletes with full lineage, row by row, under the write gate.
MAX_RETRACT_IDS = 500
#: Canonical tables a retract may remove rows from: the leaf rows an app writes. Parents (conversations, contacts,
#: transcripts and their speakers) are left out on purpose; see the module docstring.
RETRACTABLE_TABLES: Sequence[str] = (
    "conversation_messages",
    "ai_chat_messages",
    "activity_events",
    "calendar_events",
    "journal_entries",
    "profile_records",
    "financial_transactions",
    "location_events",
    "documents",
    "transcript_segments",
)


class RetractRejected(ValueError):
    """The ``retract`` field is not a list of ids this door takes."""


def retract_ids(value: Any) -> List[str]:
    """The ids a write's ``retract`` names, in order, without repeats. ``None`` or ``[]`` is no retract."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise RetractRejected("retract must be a list of record ids")
    out: List[str] = []
    seen = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise RetractRejected("retract ids must be non-empty strings")
        rid = item.strip()
        if len(rid) > 512:
            raise RetractRejected("retract ids are at most 512 characters")
        if rid not in seen:
            seen.add(rid)
            out.append(rid)
    if len(out) > MAX_RETRACT_IDS:
        raise RetractRejected(f"retract names at most {MAX_RETRACT_IDS} ids per write")
    return out


def _columns(conn: Any, table: str) -> set:
    try:
        return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return set()


def _row_dict(cursor: Any, row: Any) -> Dict[str, Any]:
    if isinstance(row, sqlite3.Row):
        return dict(row)
    return {d[0]: v for d, v in zip(cursor.description, row)}


def retract_app_records(
    conn: Any,
    *,
    source_id: str,
    record_ids: Iterable[str],
    dataset_ids: Iterable[Optional[str]],
    writer_class: Optional[str],
) -> Dict[str, int]:
    """Remove the rows ``record_ids`` name for ``source_id``; returns ``{"retracted", "missing", "refused"}``.

    Runs on a worker thread with that thread's connection (the delete takes the write gate)."""
    from ..data_explorer_row_delete import delete_database_rows
    from ..data_explorer_tables import CANONICAL_ROW_ID_COLUMN
    from ..features.provenance.writer_class import is_owner_writer
    from ..storage.canonical.canonical_store import _owner_holds_row

    datasets = {str(d) for d in dataset_ids if d}
    owner_writer = writer_class is not None and is_owner_writer(writer_class)
    tables = []
    for table in RETRACTABLE_TABLES:
        cols = _columns(conn, table)
        id_col = CANONICAL_ROW_ID_COLUMN.get(table)
        if id_col and {"source_id", "source_record_id", id_col} <= cols:
            tables.append((table, id_col, "dataset_id" in cols))
    counts = {"retracted": 0, "missing": 0, "refused": 0}
    for record_id in record_ids:
        found = False
        for table, id_col, has_dataset in tables:
            cursor = conn.execute(
                f"SELECT * FROM {table} WHERE source_id = ? AND source_record_id = ?", (source_id, record_id)
            )
            rows = [_row_dict(cursor, row) for row in cursor.fetchall()]
            if has_dataset and datasets:
                rows = [row for row in rows if str(row.get("dataset_id") or "") in datasets]
            if not rows:
                continue
            found = True
            if not owner_writer and any(_owner_holds_row(table, row) for row in rows):
                counts["refused"] += 1
                logger.warning(
                    "[PIPELINE:APP_RETRACT] refused a %s retract of an owner-held %s row: source=%s",
                    writer_class, table, source_id,
                )
                break
            delete_database_rows(conn, table_name=table, row_ids=[str(row[id_col]) for row in rows],
                                 scope="full_lineage")
            counts["retracted"] += 1
            break
        if not found:
            counts["missing"] += 1
    if any(counts.values()):
        logger.info("[PIPELINE:APP_RETRACT] source=%s retracted=%d missing=%d refused=%d", source_id,
                    counts["retracted"], counts["missing"], counts["refused"])
    return counts
