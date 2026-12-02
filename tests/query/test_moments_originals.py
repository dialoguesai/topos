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


def test_original_uses_current_installed_display_name_and_keeps_source_id():
    conn = database()
    conn.execute('ALTER TABLE conversation_messages ADD COLUMN dataset_id TEXT')
    conn.execute('INSERT INTO conversation_messages VALUES (?,?,?,?,?,?,?)', ('m', '2026-12-02', 'Full text', 'self', 1, 'custom_journal', 'mine'))
    conn.execute('CREATE TABLE source_runtime_installs(source_id TEXT, source_definition_json TEXT, scope_key TEXT, is_active INTEGER, status TEXT, updated_at TEXT)')
    def install(name, dataset, updated, active=1, status='active'):
        conn.execute('INSERT INTO source_runtime_installs VALUES (?,?,?,?,?,?)', ('custom_journal', json.dumps({'display_name': name}), json.dumps({'dataset_id': dataset}), active, status, updated))
    install('My journal', 'mine', '2026-01-01')
    install('Other journal', 'other', '2026-12-02')
    install('Wildcard journal', '*', '2026-12-02')
    install('Retired journal', 'mine', '2026-12-02', active=0)
    install('Failed journal', 'mine', '2026-12-02', status='failed')
    refs = {'records': [{'table': 'conversation_messages', 'record_id': 'm'}]}
    result = read_originals(conn, refs)[0]
    assert result['source'] == 'My journal'
    assert result['source_id'] == 'custom_journal'
    assert result['content'] == 'Full text'
    install('Renamed journal', 'mine', '2026-12-03')
    assert read_originals(conn, refs)[0]['source'] == 'Renamed journal'


def test_original_name_fallbacks_for_missing_or_invalid_metadata():
    conn = database()
    conn.execute('INSERT INTO conversation_messages VALUES (?,?,?,?,?,?)', ('m', '', 'Text', 'self', 1, 'imessage'))
    refs = {'records': [{'table': 'conversation_messages', 'record_id': 'm'}]}
    assert read_originals(conn, refs)[0]['source'] == 'iMessage'
    conn.execute("UPDATE conversation_messages SET source_id='my_custom_source'")
    conn.execute('CREATE TABLE source_runtime_installs(source_id TEXT, source_definition_json TEXT, scope_key TEXT, is_active INTEGER, status TEXT, updated_at TEXT)')
    for raw in ('invalid json', '[]', '{"display_name":42}', '{"display_name":"  "}'):
        conn.execute('INSERT INTO source_runtime_installs VALUES (?,?,?,?,?,?)', ('my_custom_source', raw, '{}', 1, 'active', '2026-01-01'))
    assert read_originals(conn, refs)[0]['source'] == 'My Custom Source'
    conn.execute("UPDATE conversation_messages SET source_id=NULL")
    assert read_originals(conn, refs)[0]['source'] == 'Original record'
