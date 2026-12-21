"""Forward-only owner claim history (migration 92); no historical rows inferred."""
import sqlite3

MIGRATION_ID = "truth_audit_v1"

# Frozen release schema. Runtime writes remain in query.truth_audit.
DDL = (
    'CREATE TABLE IF NOT EXISTS truth_events (\n        sequence INTEGER PRIMARY KEY AUTOINCREMENT,\n        check_id TEXT NOT NULL, event_kind TEXT NOT NULL, occurred_at TEXT NOT NULL,\n        payload_json TEXT NOT NULL)',
    'CREATE INDEX IF NOT EXISTS idx_truth_events_check ON truth_events(check_id, sequence)',
    'CREATE TABLE IF NOT EXISTS truth_evidence_edges (\n        edge_id INTEGER PRIMARY KEY AUTOINCREMENT, event_sequence INTEGER NOT NULL,\n        check_id TEXT NOT NULL, parent_check_id TEXT NOT NULL, edge_kind TEXT NOT NULL,\n        parent_attempt INTEGER, parent_verdict TEXT, parent_label TEXT,\n        parent_checked_at TEXT, parent_labelled_at TEXT,\n        UNIQUE(event_sequence, parent_check_id, edge_kind))',
    'CREATE INDEX IF NOT EXISTS idx_truth_edges_parent ON truth_evidence_edges(parent_check_id)',
    'CREATE INDEX IF NOT EXISTS idx_truth_edges_child ON truth_evidence_edges(check_id)',
)

def apply_truth_audit_v1_up(conn: sqlite3.Connection) -> None:
    for statement in DDL:
        conn.execute(statement)
    conn.execute("INSERT OR IGNORE INTO wiki_schema_migrations (migration_id) VALUES (?)", (MIGRATION_ID,))
    conn.commit()
