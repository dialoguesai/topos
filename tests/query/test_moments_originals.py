import json
import sqlite3

from topos.query.moments_originals import read_originals


def database():
    conn = sqlite3.connect(':memory:')
    conn.executescript('''
      CREATE TABLE pack_registry(pack_id TEXT, enabled INTEGER);
      INSERT INTO pack_registry VALUES ('journal', 1);
      CREATE TABLE signal_objects(object_id TEXT, object_type TEXT, valid_to TEXT, ontology_id TEXT, payload_json TEXT, source_refs_json TEXT, valid_from TEXT);
      CREATE TABLE journal_entries(entry_id TEXT PRIMARY KEY, entry_at TEXT, content TEXT);
      CREATE TABLE conversation_messages(message_id TEXT PRIMARY KEY, event_at TEXT, content TEXT, sender_id TEXT, is_from_self INTEGER, source_id TEXT);
    ''')
    return conn


def test_full_original_preserves_last_character_and_paragraphs():
    conn = database()
    original = ('A full paragraph, not a preview.\n\n' * 80) + 'THE VERY LAST LINE.'
    conn.execute('INSERT INTO journal_entries VALUES (?,?,?)', ('entry', '2026-12-02', original))
    refs = json.dumps([{'table': 'journal_entries', 'record_id': 'entry'}] * 2)
    conn.execute('INSERT INTO signal_objects VALUES (?,?,?,?,?,?,?)', ('fact', 'fact', None, 'journal', '{}', refs, '2026-12-02'))
    result = read_originals(conn, {'fact_ids': ['fact'], 'records': []})
    assert len(result) == 1
    assert result[0]['content'] == original and len(result[0]['content']) > 400
    assert result[0]['complete'] is True
    assert 'record_id' not in result[0]
    assert read_originals(conn, {'fact_ids': ['unrelated'], 'records': []}) == []
    conn.execute('UPDATE signal_objects SET valid_to = ?', ('2026-12-03',))
    assert read_originals(conn, {'fact_ids': ['fact'], 'records': []}) == []


def test_exact_search_record_and_deleted_or_unsupported_originals():
    conn = database()
    original = 'Their complete message\n' * 50
    conn.execute('INSERT INTO conversation_messages VALUES (?,?,?,?,?,?)', ('m', '2026-12-02', original, 'contact', 0, 'imessage'))
    rows = read_originals(conn, {'records': [{'table': 'conversation_messages', 'record_id': 'm'}]})
    assert rows[0]['content'] == original and rows[0]['authored'] is False
    for ref in [{'table': 'conversation_messages', 'record_id': 'missing'}, {'table': 'journal_entries; DROP TABLE journal_entries', 'record_id': 'm'}, {'table': [], 'record_id': 'm'}]:
        assert read_originals(conn, {'records': [ref]}) == []
    assert conn.execute('SELECT count(*) FROM journal_entries').fetchone()[0] == 0
