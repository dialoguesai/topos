"""Where a conversation took place: kept exact on its conversations row, read by the owner only (DR-77).

A recorder app sending the ``voxterm.transcript.v1`` shape may add ``latitude``, ``longitude``,
``location_accuracy_m`` and ``location_taken_at`` to each line of a recording: where the phone was when the
conversation was recorded. The node keeps them on the conversation, under the names a Grow journal entry uses, so
every door that withholds an entry's position withholds a conversation's too.

Every position here is made up: a point in the open Atlantic, nowhere anyone lives.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, Optional

import pytest

import topos.core.handlers as hub
from topos.core import state as core_state
from topos.disclosure import coordinates as coords
from topos.principal import OWNER_APP, RELAY_PRINCIPAL, THIRD_PARTY, Principal
from topos.sources.registry import VOXTERM_TRANSCRIPTS
from topos.storage.db.migrations import apply_all_migrations

LAT, LON, ACC, TAKEN = 12.3456789, -45.6789012, 8.5, "2026-10-01T09:00:05+00:00"
POSITION = {"latitude": LAT, "longitude": LON, "location_accuracy_m": ACC, "location_taken_at": TAKEN}
CLEAR = {"latitude": None, "longitude": None, "location_accuracy_m": None, "location_taken_at": None}
COLUMNS = ("latitude", "longitude", "location_accuracy_m", "location_taken_at")
SOURCE = VOXTERM_TRANSCRIPTS.source_id
DATASET = "user:default:device"
CONVERSATION = "rec_SYNTHETIC0001"

OWNER = Principal(cls=OWNER_APP, channel="uds")
AUTOMATION = Principal(cls="owner_automation", channel="cp_relay", client_id="routine_executor")
TPK = Principal(cls=THIRD_PARTY, channel="local_http", client_id="claude-desktop")
NON_OWNER_SERVED = {"cp_relay": RELAY_PRINCIPAL, "owner_automation": AUTOMATION, "legacy_none": None}


def _line(n: int = 0, conversation: str = CONVERSATION, **extra: Any) -> Dict[str, Any]:
    """One turn shaped like Earshot sends it (ToposRecord), with synthetic text."""
    return {"message_id": f"{conversation}:{n}", "conversation_id": conversation, "sender_id": f"Voice {n + 1}",
            "sender_type": "human", "content": f"A synthetic line {n}.", "event_at": f"2026-10-01T09:0{n}:00Z",
            "batch_index": 0, "segment_index": n, "is_owner": False, "speaker_key": f"spk_{n}", "revision": 1,
            "title": "Synthetic recording", **extra}


@pytest.fixture
def conn(tmp_path, pin_db_path, monkeypatch):
    db_file = tmp_path / "conversation-coords.db"
    pin_db_path(db_file)
    c = sqlite3.connect(str(db_file), check_same_thread=False)
    c.row_factory = sqlite3.Row
    apply_all_migrations(c)
    monkeypatch.setattr(core_state, "get_db_connection", lambda: c)
    monkeypatch.setattr(hub, "get_db_connection", lambda: c)
    yield c
    c.close()


async def _ingest(record: Dict[str, Any], *, writer_class: Optional[str] = None) -> Dict[str, Any]:
    from topos.ingestion.ingest_helpers import _ingest_ui_payload_direct

    return await _ingest_ui_payload_direct(dataset_id=DATASET, schema_id="voxterm.transcript.v1", payload=record,
                                           job_id=f"job-{record['message_id']}", source_id=SOURCE,
                                           defer_enrichment=True, writer_class=writer_class)


def _place(conn, conversation: str = CONVERSATION) -> Optional[tuple]:
    row = conn.execute(f"SELECT {', '.join(COLUMNS)} FROM conversations WHERE conversation_id=?",
                       (conversation,)).fetchone()
    return None if row is None else tuple(row)


# ------------------------------------------------------------------ the migration


def test_migration_adds_four_nullable_columns_and_changes_no_row(tmp_path):
    from topos.storage.db.migrations.conversations_coordinates_v1 import apply_conversations_coordinates_v1_up

    c = sqlite3.connect(str(tmp_path / "old.db"))
    c.executescript("""
        CREATE TABLE wiki_schema_migrations (migration_id TEXT PRIMARY KEY, applied_at TEXT);
        CREATE TABLE conversations (conversation_id TEXT NOT NULL, dataset_id TEXT NOT NULL, source_id TEXT,
            created_at TEXT, updated_at TEXT, PRIMARY KEY (conversation_id, dataset_id));
        INSERT INTO conversations VALUES ('c-old', 'ds', 'imessage', '2026-01-02', '2026-01-02');
    """)
    before = c.execute("SELECT * FROM conversations").fetchall()

    apply_conversations_coordinates_v1_up(c)
    apply_conversations_coordinates_v1_up(c)  # always_run: a second pass is a no-op

    info = {row[1]: row[2] for row in c.execute("PRAGMA table_info(conversations)")}
    assert {name: info[name] for name in COLUMNS} == {
        "latitude": "REAL", "longitude": "REAL", "location_accuracy_m": "REAL", "location_taken_at": "TEXT"}
    assert c.execute("SELECT conversation_id, dataset_id, source_id, created_at, updated_at "
                     "FROM conversations").fetchall() == before
    assert c.execute(f"SELECT {', '.join(COLUMNS)} FROM conversations").fetchall() == [(None, None, None, None)]


def test_migration_without_the_table_creates_nothing(tmp_path):
    from topos.storage.db.migrations.conversations_coordinates_v1 import apply_conversations_coordinates_v1_up

    c = sqlite3.connect(str(tmp_path / "empty.db"))
    c.execute("CREATE TABLE wiki_schema_migrations (migration_id TEXT PRIMARY KEY, applied_at TEXT)")
    apply_conversations_coordinates_v1_up(c)
    assert not c.execute("SELECT name FROM sqlite_master WHERE name='conversations'").fetchone()


def test_migration_is_registered_and_always_runs():
    from topos.storage.db.migrations.registry import MIGRATIONS

    spec = next(m for m in MIGRATIONS if m.id == "conversations_coordinates_v1")
    assert spec.always_run


def test_the_writer_adds_the_columns_to_a_table_it_creates_later(tmp_path):
    """A conversations table made after the migration ran (first use of the writer) still gets them."""
    from topos.storage.canonical.conversations_tables import ensure_all_tables

    c = sqlite3.connect(str(tmp_path / "late.db"))
    ensure_all_tables(c)
    present = {row[1] for row in c.execute("PRAGMA table_info(conversations)")}
    assert set(COLUMNS) <= present


# ------------------------------------------------------------------ what a line says about the place


@pytest.mark.parametrize("payload, expected", [
    (POSITION, POSITION),                                                   # a position: stored
    ({"latitude": "12.5", "longitude": "-45.25"},
     {"latitude": 12.5, "longitude": -45.25, "location_accuracy_m": None, "location_taken_at": None}),
    (CLEAR, CLEAR),                                                         # both halves null: cleared
    ({"latitude": None, "longitude": None}, CLEAR),
    ({}, None),                                                             # left out: unchanged
    ({"latitude": None}, None),                                             # half a clear is no clear
    ({"latitude": None, "longitude": LON}, None),
    ({"latitude": 123.0, "longitude": LON}, None),                          # a bad value never clears
    ({"latitude": "", "longitude": ""}, None),
])
def test_place_update(payload, expected):
    assert coords.place_update(payload) == expected


def test_the_parser_carries_the_place_beside_the_message_not_in_it():
    from topos.ingestion.parsers.voxterm_parser import CONVERSATION_PLACE_KEY, VoxtermTranscriptParser
    from topos.ingestion.sources.base import RawRecord

    parser = VoxtermTranscriptParser(dataset_id="ds")
    out = parser.parse(RawRecord(record_id="r", payload=_line(**POSITION))).payload
    assert out[CONVERSATION_PLACE_KEY] == POSITION
    assert "latitude" not in json.dumps(out.get("_metadata") or {})
    assert not set(COLUMNS) & set(out)
    assert CONVERSATION_PLACE_KEY not in parser.parse(RawRecord(record_id="r", payload=_line())).payload


# ------------------------------------------------------------------ ingest keeps it on the conversation


@pytest.mark.asyncio
async def test_ingest_keeps_the_exact_place_on_the_conversation_only(conn):
    result = await _ingest(_line(0, **POSITION))
    assert result["status"] == "ok", result

    assert _place(conn) == (LAT, LON, ACC, TAKEN)
    message = conn.execute("SELECT * FROM conversation_messages WHERE message_id=?", (f"{CONVERSATION}:0",)).fetchone()
    assert message is not None and str(LAT) not in json.dumps(dict(message))
    # No derived layer is handed the place.
    handed = result["_enrichment_ctx"]["canonical_records"]
    assert handed and str(LAT) not in json.dumps(handed, default=str)


@pytest.mark.asyncio
async def test_a_line_without_a_place_keeps_it_nulls_clear_it_and_a_new_one_replaces_it(conn):
    await _ingest(_line(0, **POSITION))
    await _ingest(_line(1))  # the fields left out: kept
    assert _place(conn) == (LAT, LON, ACC, TAKEN)

    moved = {"latitude": -12.5, "longitude": 45.25}
    await _ingest(_line(2, **moved))  # a new position replaces all four together
    assert _place(conn) == (-12.5, 45.25, None, None)

    await _ingest(_line(3, latitude=123.0, longitude=LON))  # unusable: not stored, and not a removal
    assert _place(conn) == (-12.5, 45.25, None, None)

    await _ingest(_line(0, **CLEAR))  # the owner removed it in the app
    assert _place(conn) == (None, None, None, None)


@pytest.mark.asyncio
async def test_each_conversation_keeps_its_own_place(conn):
    await _ingest(_line(0, "rec_SYNTHETIC_A", **POSITION))
    await _ingest(_line(0, "rec_SYNTHETIC_B"))
    assert _place(conn, "rec_SYNTHETIC_A") == (LAT, LON, ACC, TAKEN)
    assert _place(conn, "rec_SYNTHETIC_B") == (None, None, None, None)


@pytest.mark.asyncio
async def test_a_declined_line_changes_no_place(conn):
    """A line the store refuses (an app rewriting a line the owner wrote) carries no place in either."""
    await _ingest(_line(0), writer_class="owner_app")
    result = await _ingest(_line(0, content="An app's rewrite.", **POSITION), writer_class="cp_relay")
    assert result["status"] == "error"
    assert _place(conn) == (None, None, None, None)


def test_a_place_reaches_only_a_row_recorded_under_the_writing_source(conn):
    from topos.storage.canonical.conversations_tables import ConversationsTablesManager

    ConversationsTablesManager(conn).ensure_tables()
    conn.execute("INSERT INTO conversations (conversation_id, dataset_id, source_id) VALUES (?, ?, ?)",
                 ("thread-other", DATASET, "imessage"))
    changed = ConversationsTablesManager(conn)._set_conversation_places({"thread-other": POSITION}, DATASET, SOURCE)
    assert changed == 0 and _place(conn, "thread-other") == (None, None, None, None)


@pytest.mark.asyncio
async def test_app_ingest_door_passes_the_place_through(conn):
    from topos.core.handlers import handle_control_plane_request

    out = await handle_control_plane_request(
        {"id": "req-place", "type": "app_ingest",
         "payload": {"user_id": "user", "dataset_id": DATASET, "source_id": SOURCE,
                     "records": [_line(0, **POSITION), _line(1, **POSITION)]}},
        principal=OWNER,
    )
    assert out["status"] == "ok", out
    assert _place(conn) == (LAT, LON, ACC, TAKEN)


# ------------------------------------------------------------------ who reads it


async def _table_rows(table: str, principal, **payload: Any) -> list:
    from topos.core.handlers import handle_control_plane_request

    out = await handle_control_plane_request(
        {"id": f"req-{table}", "type": "get_table_rows", "payload": {"table_name": table, **payload}},
        principal=principal,
    )
    assert out["status"] == "ok", out
    return out["payload"]["rows"]


@pytest.mark.asyncio
async def test_the_owners_map_reads_located_conversations_newest_first(conn):
    """The web app's map reads ``conversations`` ordered by when the place was taken, newest first."""
    await _ingest(_line(0, "rec_SYNTHETIC_OLD", **{**POSITION, "location_taken_at": "2026-09-01T10:00:00+00:00"}))
    await _ingest(_line(0, "rec_SYNTHETIC_NEW", **POSITION))
    await _ingest(_line(0, "rec_SYNTHETIC_NONE"))

    rows = await _table_rows("conversations", OWNER, order_by="location_taken_at", order_dir="desc")
    assert [r["conversation_id"] for r in rows] == ["rec_SYNTHETIC_NEW", "rec_SYNTHETIC_OLD", "rec_SYNTHETIC_NONE"]
    assert {name: rows[0][name] for name in COLUMNS} == POSITION


@pytest.mark.asyncio
@pytest.mark.parametrize("who", list(NON_OWNER_SERVED))
async def test_table_tools_withhold_the_place_from_everyone_else(conn, who):
    await _ingest(_line(0, **POSITION))
    principal = NON_OWNER_SERVED[who]

    rows = await _table_rows("conversations", principal)
    assert rows and all(not set(COLUMNS) & set(row) for row in rows)
    assert rows[0]["conversation_id"] == CONVERSATION  # the rest of the row is served as before
    raw_tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'raw_%'")]
    served = list(rows)
    for table in raw_tables:
        served += await _table_rows(table, principal)
    assert str(LAT) not in json.dumps(served, default=str)


@pytest.mark.asyncio
async def test_sorting_by_the_place_is_ignored_for_everyone_else(conn):
    await _ingest(_line(0, "rec_SYNTHETIC_S", latitude=-60.0, longitude=LON))
    await _ingest(_line(0, "rec_SYNTHETIC_N", latitude=60.0, longitude=LON))
    default = [r["conversation_id"] for r in await _table_rows("conversations", RELAY_PRINCIPAL)]
    for column in ("latitude", "location_taken_at"):
        sorted_rows = await _table_rows("conversations", RELAY_PRINCIPAL, order_by=column, order_dir="desc")
        assert [r["conversation_id"] for r in sorted_rows] == default
    owner = await _table_rows("conversations", OWNER, order_by="latitude", order_dir="desc")
    assert [r["latitude"] for r in owner] == [60.0, -60.0]


@pytest.mark.asyncio
async def test_third_party_is_refused_the_table_tools_outright(conn):
    from topos.core.handlers import handle_control_plane_request

    await _ingest(_line(0, **POSITION))
    out = await handle_control_plane_request(
        {"id": "req-tp", "type": "get_table_rows", "payload": {"table_name": "conversations"}}, principal=TPK)
    assert out["status"] == "error" and str(LAT) not in json.dumps(out)


def test_grantee_query_packet_drops_the_place_even_when_a_grant_names_a_transform():
    from topos.query.disclosure import DisclosureFilterPipeline
    from topos.query.types import RetrievalBundle

    row = {"_table": "conversations", "conversation_id": CONVERSATION, **POSITION}
    transforms = [{"table_id": "conversations", "field": "latitude", "transform_id": "coordinates_to_10km"}]
    out = DisclosureFilterPipeline().apply(RetrievalBundle(context_packet={"rows": [row]}),
                                           field_transforms=transforms, disclosure_tier="default_disclosure")
    served = out.context_packet["rows"]
    assert served and not set(COLUMNS) & set(served[0])
