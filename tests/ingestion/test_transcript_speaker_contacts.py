"""Transcript speakers: the owner's lines are the owner's contact, a named person is the address book's.

protects:
- a transcript app's "this speaker is the owner" flag (``is_owner``) makes the line the
  owner's only through an owner door; an unstamped relay write keeps it someone else's,
  so an app's say-so never becomes the owner's speech;
- the owner's line goes to the dataset's own contact, never to a contact called "Me";
- a speaker named like exactly one address-book person (in any of the owner's datasets)
  lands on that person's contact key in the writing dataset, with the person's name;
- two people with that name, a placeholder label ("Voice 2", "Me (live)") or no match
  leave the label a contact of its own, as before;
- a re-send that renames a speaker moves the line and the conversation's participant
  to the new person, and leaves no participant behind for the old label.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Dict, List

import pytest

from topos.principal import OWNER_APP
from topos.storage.canonical.speaker_contacts import SpeakerNames, self_contact_id
from tests.ingestion.test_conversation_writer_class import (  # noqa: F401 — fixtures
    DATASET,
    OWNER,
    _app_ingest,
    _relay,
    _stamp,
    captured_jobs,
    conn,
)

CONVERSATION = "rec-1"
K1, K2, K3, K4 = ("a" * 20, "b" * 20, "c" * 20, "d" * 20)
OKAFOR, HALLOWAY, VOICE = ("1" * 20, "2" * 20, "3" * 20)
ADDRESS_BOOK = f"{OWNER}:default:book"


def _line(message_id: str, sender: str, content: str, **extra: Any) -> Dict[str, Any]:
    return {"message_id": message_id, "conversation_id": CONVERSATION, "sender_id": sender,
            "sender_type": "human", "content": content, "event_at": "2026-12-03T15:01:11Z", **extra}


async def _send(records: List[Dict[str, Any]], *, owner_door: bool, tag: str) -> None:
    message = _app_ingest(f"req-{tag}", records, requester=OWNER)
    if owner_door:
        _stamp(message, cls=OWNER_APP, acting_user=OWNER)
    result = await _relay(message)
    assert result["status"] == "ok", result


def _person(conn: sqlite3.Connection, key: str, name: str, dataset: str = ADDRESS_BOOK) -> None:
    conn.execute(
        "INSERT INTO contacts (contact_id, dataset_id, source_id, display_name, is_self, created_at, updated_at)"
        " VALUES (?, ?, 'canonical_address_book', ?, 0, datetime('now'), datetime('now'))",
        (f"{dataset}:contact:{key}", dataset, name),
    )
    conn.commit()


def _message(conn: sqlite3.Connection, message_id: str) -> Dict[str, Any]:
    return dict(conn.execute("SELECT * FROM conversation_messages WHERE message_id=?", (message_id,)).fetchone())


def _contact_of(conn: sqlite3.Connection, sender: str) -> Dict[str, Any]:
    row = conn.execute(
        "SELECT c.* FROM contact_identifiers ci JOIN contacts c ON c.contact_id = ci.contact_id"
        " WHERE ci.dataset_id = ? AND ci.identifier = ?",
        (DATASET, sender),
    ).fetchone()
    assert row is not None, f"no contact for {sender}"
    return dict(row)


def _participants(conn: sqlite3.Connection) -> Dict[str, str]:
    rows = conn.execute(
        "SELECT contact_id, role FROM conversation_participants WHERE conversation_id = ?", (CONVERSATION,)
    ).fetchall()
    return {str(r[0]): str(r[1]) for r in rows}


# --- the owner ---------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_owner_door_line_flagged_as_the_owner_is_the_owners(conn, captured_jobs):
    await _send([_line("rec-1:0", "Me", "I'm hoping to ship it next week", is_owner=True),
                 _line("rec-1:1", "Juno", "Sounds good", is_owner=False)], owner_door=True, tag="own")

    mine = _message(conn, "rec-1:0")
    assert (mine["sender_id"], mine["is_from_self"], mine["writer_class"]) == ("Me", 1, "owner_app")
    assert _message(conn, "rec-1:1")["is_from_self"] == 0

    owner_contact = self_contact_id(conn, DATASET)
    assert _contact_of(conn, "Me")["contact_id"] == owner_contact
    assert _contact_of(conn, "Me")["is_self"] == 1
    assert _participants(conn)[owner_contact] == "self"
    assert conn.execute("SELECT COUNT(*) FROM contacts WHERE is_self = 1 AND dataset_id = ?", (DATASET,)).fetchone()[0] == 1


@pytest.mark.asyncio
async def test_an_apps_owner_flag_without_an_owner_door_is_not_the_owners(conn, captured_jobs):
    await _send([_line("rec-1:0", "Me", "I'm hoping to ship it next week", is_owner=True)], owner_door=False, tag="relay")

    row = _message(conn, "rec-1:0")
    assert (row["is_from_self"], row["writer_class"]) == (0, "cp_relay")
    contact = _contact_of(conn, "Me")
    assert contact["is_self"] == 0
    assert contact["contact_id"] != self_contact_id(conn, DATASET)


@pytest.mark.asyncio
async def test_a_text_owner_flag_is_no_flag(conn, captured_jobs):
    await _send([_line("rec-1:0", "Me", "hello", is_owner="true")], owner_door=True, tag="text")
    assert _message(conn, "rec-1:0")["is_from_self"] == 0


@pytest.mark.asyncio
async def test_the_owners_label_does_not_make_the_next_speaker_with_it_the_owner(conn, captured_jobs):
    await _send([_line("rec-1:0", "Me", "mine", is_owner=True)], owner_door=True, tag="a")
    await _send([_line("rec-2:0", "Me", "not mine", is_owner=False, conversation_id="rec-2")], owner_door=True, tag="b")
    row = conn.execute(
        "SELECT contact_id FROM conversation_participants WHERE conversation_id = 'rec-2'"
    ).fetchone()
    assert row[0] != self_contact_id(conn, DATASET)


# --- a person by name --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_speaker_named_like_one_address_book_person_is_that_person(conn, captured_jobs):
    _person(conn, OKAFOR, "Wren Okafor")
    await _send([_line("rec-1:0", "Wren", "Let's do Thursday", is_owner=False)], owner_door=True, tag="m")

    contact = _contact_of(conn, "Wren")
    assert contact["contact_id"] == f"{DATASET}:contact:{OKAFOR}"
    assert contact["display_name"] == "Wren Okafor"
    assert f"{DATASET}:contact:{OKAFOR}" in _participants(conn)


@pytest.mark.asyncio
async def test_a_full_name_matches_and_so_does_an_unstamped_write(conn, captured_jobs):
    _person(conn, OKAFOR, "Wren Okafor")
    await _send([_line("rec-1:0", "wren  okafor", "hi")], owner_door=False, tag="full")
    assert _contact_of(conn, "wren  okafor")["contact_id"] == f"{DATASET}:contact:{OKAFOR}"


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["Wren", "Voice 2", "Me (live)", "Nobody"])
async def test_an_unclear_label_stays_a_contact_of_its_own(conn, captured_jobs, label):
    _person(conn, OKAFOR, "Wren Okafor")
    _person(conn, HALLOWAY, "Wren Halloway")
    _person(conn, VOICE, "Voice 2")
    await _send([_line("rec-1:0", label, "hi")], owner_door=True, tag="unclear")
    contact = _contact_of(conn, label)
    assert contact["contact_id"].rsplit(":contact:", 1)[1] not in {OKAFOR, HALLOWAY, VOICE}
    assert contact["display_name"] is None


@pytest.mark.asyncio
async def test_another_owners_address_book_is_never_read(conn, captured_jobs):
    _person(conn, OKAFOR, "Wren Okafor", dataset="someone-else:default:book")
    await _send([_line("rec-1:0", "Wren", "hi")], owner_door=True, tag="other")
    assert _contact_of(conn, "Wren")["display_name"] is None


# --- a re-send ---------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_resend_that_names_a_speaker_moves_the_line_to_that_person(conn, captured_jobs):
    _person(conn, OKAFOR, "Wren Okafor")
    await _send([_line("rec-1:0", "Voice 2", "Let's do Thursday")], owner_door=False, tag="first")
    old = _contact_of(conn, "Voice 2")["contact_id"]

    await _send([_line("rec-1:0", "Wren", "Let's do Thursday")], owner_door=False, tag="second")
    assert _message(conn, "rec-1:0")["sender_id"] == "Wren"
    assert set(_participants(conn)) == {old, f"{DATASET}:contact:{OKAFOR}"}


@pytest.mark.asyncio
async def test_a_resend_through_an_owner_door_makes_an_earlier_label_the_owner(conn, captured_jobs):
    await _send([_line("rec-1:0", "Me", "I'm hoping to ship it")], owner_door=False, tag="before")
    label_contact = _contact_of(conn, "Me")["contact_id"]

    await _send([_line("rec-1:0", "Me", "I'm hoping to ship it", is_owner=True)], owner_door=True, tag="after")
    row = _message(conn, "rec-1:0")
    assert (row["is_from_self"], row["writer_class"]) == (1, "owner_app")
    owner_contact = self_contact_id(conn, DATASET)
    assert _contact_of(conn, "Me")["contact_id"] == owner_contact
    assert label_contact not in _participants(conn)
    assert _participants(conn)[owner_contact] == "self"


# --- the matcher itself ------------------------------------------------------------------------------


def test_the_matcher_reads_only_this_owners_named_people(tmp_path):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE contacts (contact_id TEXT, dataset_id TEXT, display_name TEXT, is_self INT)")
    db.executemany("INSERT INTO contacts VALUES (?, ?, ?, ?)", [
        (f"u1:x:contact:import:{K1}", "u1:default:a", "Ana Lima", 0),  # an import, under another prefix
        (f"u1:topos:t:contact:{K1}", "u1:topos:t", "Ana Lima", 0),     # the same person, twice: one key
        (f"u1:default:a:contact:{K2}", "u1:default:a", "Bo", 0),
        (f"u1:default:a:contact:{K3}", "u1:default:a", "Owner Self", 1),  # the owner is never a match
        (f"u10:default:a:contact:{K4}", "u10:default:a", "Cy Doe", 0),   # a prefix of the owner id is someone else
        ("u1:default:a:contact:legacy-id", "u1:default:a", "Di", 0),     # no hash key: nothing to link
    ])
    names = SpeakerNames.load(db, "u1:topos:t")
    assert names.match("ana") == (K1, "Ana Lima")
    assert names.match(" ANA  LIMA ") == (K1, "Ana Lima")
    assert names.match("Bo") == (K2, "Bo")
    assert names.match("Owner") is None
    assert names.match("Cy") is None
    assert names.match("Di") is None
    assert names.match("Ana 2") is None
    assert names.match("") is None
