"""Where a conversation took place: four nullable columns on conversations (DISCLOSURE_RULES DR-77).

Additive only. Each column is added when missing and nothing else happens: no row is read, rewritten or deleted,
and an existing conversation reads NULL until its app sends it again with a position. ``always_run`` like the
journal coordinate step (91), because a database can create ``conversations`` after this step first ran (the
conversations writer creates its tables on first use).

The names are the ones a ``journal_entries`` row uses, so every door that withholds a journal entry's position by
column name withholds a conversation's too. The values are owner-only; see ``topos.disclosure.coordinates``.
"""

from __future__ import annotations

import sqlite3

MIGRATION_ID = "conversations_coordinates_v1"

#: Column -> SQLite type. Names match the incoming record fields and ``journal_entries``.
COLUMNS: tuple[tuple[str, str], ...] = (
    ("latitude", "REAL"),
    ("longitude", "REAL"),
    ("location_accuracy_m", "REAL"),
    ("location_taken_at", "TEXT"),
)


def add_conversation_coordinate_columns(conn: sqlite3.Connection) -> None:
    """Add whichever of the four columns ``conversations`` lacks. Shared with the conversations writer."""
    present = {row[1] for row in conn.execute("PRAGMA table_info(conversations)").fetchall()}
    if not present:
        return
    for column, col_type in COLUMNS:
        if column not in present:
            conn.execute(f"ALTER TABLE conversations ADD COLUMN {column} {col_type}")


def apply_conversations_coordinates_v1_up(conn: sqlite3.Connection) -> None:
    add_conversation_coordinate_columns(conn)
    conn.execute(
        "INSERT OR IGNORE INTO wiki_schema_migrations (migration_id) VALUES (?)",
        (MIGRATION_ID,),
    )
    conn.commit()
