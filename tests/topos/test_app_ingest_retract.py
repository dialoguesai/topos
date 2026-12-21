"""An app takes back records it sent (``app_ingest``'s ``retract``; ``ingestion/app_retract.py``).

The case it exists for: a transcript app sends a preview line by line while recording, then the finished turns
under other ids after Stop. Without a retract the node keeps both, so the conversation holds its words twice (and,
with live speakers, the owner's lines twice for the claim lane)."""

from __future__ import annotations

import sqlite3

import pytest

from topos.core.handlers import handle_control_plane_request
from topos.ingestion import app_retract
from topos.storage.canonical.conversations_tables import ensure_all_tables
from topos.storage.db.migrations import apply_all_migrations

SOURCE = "voxterm_transcripts"
DATASET = "user-1:default:device1"
REC = "rec_test"


def _line(message_id: str, text: str, *, sender: str = "Me", owner: bool = True) -> dict:
    return {
        "message_id": message_id, "conversation_id": REC, "sender_id": sender, "sender_type": "human",
        "content": text, "event_at": "2026-12-04T20:16:42.000Z", "is_owner": owner, "title": "Standup",
    }


@pytest.fixture
def node(monkeypatch, tmp_path):
    conn = sqlite3.connect(str(tmp_path / "retract.db"), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    apply_all_migrations(conn)
    ensure_all_tables(conn)
    monkeypatch.setattr("topos.core.state.get_db_connection", lambda: conn)
    monkeypatch.setattr("topos.core.handlers.get_db_connection", lambda: conn)
    monkeypatch.setattr("topos.pipeline.job_runner.start_pipeline_worker", lambda *_: None)
    yield conn
    conn.close()


async def _write(records=None, retract=None, *, req="req"):
    payload = {"user_id": "user-1", "dataset_id": DATASET, "source_id": SOURCE, "records": records or []}
    if retract is not None:
        payload["retract"] = retract
    return await handle_control_plane_request({"id": req, "type": "app_ingest", "payload": payload})


def _ids(conn) -> list:
    rows = conn.execute(
        "SELECT message_id FROM conversation_messages WHERE source_id = ? ORDER BY message_id", (SOURCE,)
    ).fetchall()
    return [row[0] for row in rows]


def _raw_ids(conn) -> list:
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'raw_%voxterm%'").fetchall()]
    out = []
    for table in tables:
        out += [r[0] for r in conn.execute(f"SELECT source_record_id FROM {table}").fetchall()]
    return sorted(out)


@pytest.mark.asyncio
async def test_the_finished_turns_and_the_retract_of_the_preview_leave_only_the_turns(node) -> None:
    live = [_line(f"{REC}:live:{i}", f"draft line {i}", sender="Voice (live)", owner=False) for i in range(3)]
    assert (await _write(live, req="live"))["status"] == "ok"
    final = [_line(f"{REC}:0", "the finished first turn"), _line(f"{REC}:1", "the second", sender="Voice 1",
                                                                  owner=False)]
    out = await _write(final, retract=[f"{REC}:live:{i}" for i in range(3)] + [f"{REC}:live:9"], req="final")

    assert out["status"] == "ok"
    assert out["payload"]["records_processed"] == 2
    assert out["payload"]["records_retracted"] == 3
    assert out["payload"]["retract_missing"] == 1  # an id never sent is not an error: a retract is idempotent
    assert out["payload"]["retract_refused"] == 0
    assert _ids(node) == [f"{REC}:0", f"{REC}:1"]
    # The raw copy goes too, or a reprocess of the source would bring the preview back.
    assert _raw_ids(node) == [f"{REC}:0", f"{REC}:1"]


@pytest.mark.asyncio
async def test_a_retract_alone_is_a_write_and_a_second_one_finds_nothing(node) -> None:
    await _write([_line(f"{REC}:live:0", "preview", owner=False)], req="live")

    first = await _write(retract=[f"{REC}:live:0"], req="r1")
    again = await _write(retract=[f"{REC}:live:0"], req="r2")

    assert first["status"] == "ok" and first["payload"]["records_retracted"] == 1
    assert first["payload"]["records_total"] == 0
    assert again["status"] == "ok"
    assert again["payload"]["records_retracted"] == 0 and again["payload"]["retract_missing"] == 1
    assert _ids(node) == []


@pytest.mark.asyncio
async def test_a_retract_reaches_only_the_writing_source(node) -> None:
    """Another source's row under the same id is not the app's to take back."""
    await _write([_line("shared-id", "kept")], req="w")
    node.execute("UPDATE conversation_messages SET source_id = 'another_source' WHERE message_id = 'shared-id'")
    node.commit()

    out = await _write(retract=["shared-id"], req="r")

    assert out["payload"]["records_retracted"] == 0 and out["payload"]["retract_missing"] == 1
    assert node.execute("SELECT COUNT(*) FROM conversation_messages WHERE message_id='shared-id'").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_a_write_with_neither_records_nor_a_retract_is_refused(node) -> None:
    out = await _write(retract=[], req="empty")
    assert out["status"] == "error" and out["error_code"] == "schema_validation"


@pytest.mark.parametrize("bad", ["rec:live:0", [""], [3], ["x" * 513], [f"id-{i}" for i in range(501)]])
@pytest.mark.asyncio
async def test_a_retract_that_is_not_a_short_list_of_ids_is_refused_before_anything_is_written(node, bad) -> None:
    out = await _write([_line(f"{REC}:0", "not written")], retract=bad, req="bad")
    assert out["status"] == "error" and out["error_code"] == "schema_validation"
    assert _ids(node) == []


@pytest.mark.asyncio
async def test_a_writer_that_cannot_rewrite_an_owner_held_row_cannot_retract_it(node) -> None:
    """The rewrite rule (canonical_store._owner_holds_row) holds for a retract too: a grantee's app does not take
    back what the owner's own app wrote; the owner's app may."""
    await _write([_line("m1", "the owner's line")], req="w")
    node.execute("UPDATE conversation_messages SET writer_class = 'owner_app' WHERE message_id = 'm1'")
    node.commit()

    grantee = app_retract.retract_app_records(node, source_id=SOURCE, record_ids=["m1"], dataset_ids=[DATASET],
                                              writer_class="cp_relay")
    assert grantee == {"retracted": 0, "missing": 0, "refused": 1}
    assert _ids(node) == ["m1"]

    own_app = app_retract.retract_app_records(node, source_id=SOURCE, record_ids=["m1"], dataset_ids=[DATASET],
                                              writer_class="owner_app")
    assert own_app == {"retracted": 1, "missing": 0, "refused": 0}
    assert _ids(node) == []


@pytest.mark.asyncio
async def test_a_retract_never_reaches_another_dataset(node) -> None:
    await _write([_line("m1", "a line", sender="Voice", owner=False)], req="w")
    node.execute("UPDATE conversation_messages SET dataset_id = 'someone-else:default:device' WHERE message_id='m1'")
    node.commit()

    out = app_retract.retract_app_records(node, source_id=SOURCE, record_ids=["m1"], dataset_ids=[DATASET],
                                          writer_class="owner_app")

    assert out == {"retracted": 0, "missing": 1, "refused": 0}
    assert _ids(node) == ["m1"]
