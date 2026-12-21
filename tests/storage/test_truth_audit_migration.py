"""Release installation creates empty forward history and preserves existing events."""
import sqlite3
import pytest
from topos.query.truth_audit import DDL
from topos.storage.db.migrations.registry import MIGRATIONS

@pytest.mark.parametrize('existing', [False, True])
def test_claim_audit_upgrade_is_registered_idempotent_and_never_backfills(existing):
    specs = [m for m in MIGRATIONS if m.id == 'truth_audit_v1']
    assert len(specs) == 1
    spec = specs[0]
    assert spec.order == 92 and not spec.always_run
    conn = sqlite3.connect(':memory:')
    conn.execute('CREATE TABLE wiki_schema_migrations (migration_id TEXT PRIMARY KEY)')
    if existing:
        for sql in DDL:
            conn.execute(sql)
        conn.execute("INSERT INTO truth_events(check_id,event_kind,occurred_at,payload_json) VALUES ('fixture','attempt','2026-11-30','{}')")
        conn.execute("INSERT INTO truth_evidence_edges(event_sequence,check_id,parent_check_id,edge_kind) VALUES (1,'fixture','parent','source_record_reuse')")
    spec.fn(conn)
    spec.fn(conn)
    assert conn.execute('SELECT count(*) FROM truth_events').fetchone()[0] == int(existing)
    assert conn.execute('SELECT count(*) FROM truth_evidence_edges').fetchone()[0] == int(existing)
    assert conn.execute("SELECT count(*) FROM wiki_schema_migrations WHERE migration_id='truth_audit_v1'").fetchone()[0] == 1
    conn.close()
