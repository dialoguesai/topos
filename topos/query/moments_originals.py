"""Full canonical originals for the owner's Moments reader, never an app-grant read.

Called only after the owner-app bridge resolves a candidate in the trusted local
Moments service. No free-form SQL, file paths, or excerpt-to-record guessing.
"""
from __future__ import annotations

import json

from . import pack_facts
from ..sources.registry import REGISTRY

# Canonical text records. Identifiers come from actual fact provenance or search rows.
_TABLES = {
    'journal_entries': ('entry_id', 'entry_at'),
    'conversation_messages': ('message_id', 'event_at'),
    'ai_chat_messages': ('message_id', 'timestamp'),
    'transcript_segments': ('segment_id', 'start_time'),
}


def _source_name(conn, source_id, dataset_id):
    """Prefer persisted install metadata so custom names survive node restarts."""
    columns = {r[1] for r in conn.execute('PRAGMA table_info(source_runtime_installs)')}
    if {'source_id', 'source_definition_json', 'scope_key', 'is_active', 'status', 'updated_at'} <= columns:
        rows = conn.execute(
            """SELECT source_definition_json, scope_key FROM source_runtime_installs
               WHERE source_id=? AND is_active=1 AND status IN ('installed', 'active', 'ready')
               ORDER BY updated_at DESC""", (source_id,),
        ).fetchall()
        candidates = []
        for raw_definition, raw_scope in rows:
            try:
                definition, scope = json.loads(raw_definition), json.loads(raw_scope)
            except (ValueError, TypeError):
                continue
            if not isinstance(definition, dict) or not isinstance(scope, dict):
                continue
            source_dataset = scope.get('dataset_id') or '*'
            if dataset_id and source_dataset not in ('*', dataset_id):
                continue
            name = definition.get('display_name')
            if isinstance(name, str) and name.strip():
                candidates.append((source_dataset == dataset_id, name.strip()))
        if candidates:
            # Prefer a definition for this record's dataset over a wildcard install.
            return max(candidates, key=lambda candidate: candidate[0])[1]
    definition = REGISTRY.get(source_id)
    if definition and definition.display_name.strip():
        return definition.display_name.strip()
    return source_id.replace('_', ' ').replace('-', ' ').strip().title() or 'Original record'


def read_originals(conn, references):
    if not isinstance(references, dict):
        raise ValueError('Invalid original references')
    ids = references.get('fact_ids', [])
    refs = references.get('records', [])
    if (not isinstance(ids, list) or len(ids) > 100 or
            not all(isinstance(i, str) and 0 < len(i) <= 64 for i in ids) or
            not isinstance(refs, list) or len(refs) > 100):
        raise ValueError('Invalid original references')
    refs = list(refs)
    if ids:
        # Only still-active facts in enabled packs can resolve provenance.
        for row in pack_facts._rows(conn, pack_facts.enabled_packs(conn), ids, None):
            try:
                attached = json.loads(row[2] or '[]')
            except (ValueError, TypeError):
                continue
            if isinstance(attached, list):
                refs.extend(attached)
    seen, out, source_names = set(), [], {}
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        table, record_id = ref.get('table'), ref.get('record_id')
        if not isinstance(table, str) or table not in _TABLES or not isinstance(record_id, str) or not 0 < len(record_id) <= 2048:
            continue
        if (table, record_id) in seen:
            continue
        seen.add((table, record_id))
        key, time_column = _TABLES[table]
        columns = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
        if key not in columns or 'content' not in columns:
            continue
        row = conn.execute(f'SELECT * FROM "{table}" WHERE "{key}" = ?', (record_id,)).fetchone()
        if row is None:
            continue
        # sqlite Row and tuple cursors are both used by node readers.
        names = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
        record = dict(zip(names, row))
        content = record.get('content')
        if not isinstance(content, str):
            continue
        at = record.get(time_column) or record.get('event_at') or record.get('created_at') or ref.get('date')
        authored = (True if table == 'journal_entries' else
                    bool(record.get('is_from_self')) or record.get('sender_id') == 'self' if table == 'conversation_messages' else
                    str(record.get('sender_type') or record.get('role') or '').lower() in {'user', 'human'} if table == 'ai_chat_messages' else
                    record.get('actor_role') == 'authored')
        source_id = record.get('source_id') or ''
        source_key = (source_id, record.get('dataset_id') or '')
        if source_key not in source_names:
            source_names[source_key] = _source_name(conn, source_id, source_key[1])
        out.append({'source': source_names[source_key], 'source_id': source_id,
                    'date': str(at or ''), 'authored': authored,
                    'content': content, 'complete': True})
    return out
