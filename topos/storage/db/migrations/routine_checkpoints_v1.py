"""Migration 93. Create owner-node routine checkpoint tables without rewriting run history."""
import sqlite3

MIGRATION_ID = "routine_checkpoints_v1"


def create_routine_checkpoints(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS routine_step_results (
            run_id TEXT NOT NULL REFERENCES routine_runs(id) ON DELETE CASCADE,
            ordinal INTEGER NOT NULL,
            claim TEXT NOT NULL,
            output TEXT,
            PRIMARY KEY(run_id, ordinal),
            UNIQUE(run_id, claim)
        )
        """
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS routine_hop_receipts (
            run_id TEXT NOT NULL REFERENCES routine_runs(id) ON DELETE CASCADE,
            ordinal INTEGER NOT NULL,
            fingerprint TEXT NOT NULL,
            token TEXT NOT NULL,
            receipt TEXT,
            PRIMARY KEY(run_id, ordinal)
        )
    """)


def apply_routine_checkpoints_v1_up(conn: sqlite3.Connection) -> None:
    create_routine_checkpoints(conn)
    conn.execute("INSERT OR IGNORE INTO wiki_schema_migrations (migration_id) VALUES (?)", (MIGRATION_ID,))
    conn.commit()
