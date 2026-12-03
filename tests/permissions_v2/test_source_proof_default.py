"""DR-81: proof of origin comes with every source by default.

protects: until 3 Dec 2026 a row proved it was the owner's own only after a separate owner step per
source (a receipt naming one app id, a standing statement, a signed export). The node's own readers of
the coding tools had no proof path at all, and a first-party journaling app whose id changed fell out
of its receipt, so on one owner's node every new row but one capture app's was withheld before the
review model read it, for a month, with nothing shown. The owner's ruling: turning a source on is the
statement. These tests hold the three halves of that:

- every bundled source declares how its rows prove out, so a new source cannot ship with no answer;
- a row the node's own reader wrote, and a row stamped by a first-party capture app on its own source,
  prove with no receipt, while every forgery the older tests stop still fails;
- the owner keeps the last word: "not mine", turning the source off, or the switch.
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from tests.permissions_v2.test_ai_chat_capture_provenance import (  # noqa: F401 (fixtures and helpers)
    OWNER, PROMPT, _capture, _identity, _resolver, db)
from tests.permissions_v2.test_ai_chat_capture_provenance import _proven as _resolver_proven
from topos.features.provenance.writer_class import NODE_READER_APP_PREFIX, node_reader_app_id, writer_app_for_principal
from topos.permissions_v2 import capture_receipts as cr
from topos.permissions_v2 import ownership, source_proof, switches
from topos.permissions_v2.canonical import PolicyError
from topos.permissions_v2.message_evidence import _source_checks
from topos.sources.definitions import accepts_app_ingest, is_file_delivery
from topos.sources.registry import BUNDLED_REGISTRY

RESOURCE = "resource-1"
DATASET = f"{OWNER}:topos:default"
READER_SOURCE = "claude_code_sessions"
JOURNAL_SOURCE, JOURNAL_APP = "grow_journal", "grow-app"
SWITCH = switches.SOURCE_PROOF_DEFAULT.name

#: What each bundled source declares today. A new source, or a changed delivery, must be decided here.
DECLARED = {
    "claude_code_sessions": "node_reader", "codex_sessions": "node_reader", "cursor_sessions": "node_reader",
    "chatgpt_ui_conversation": "capture_app", "browser_events": "capture_app", "browser_visits": "capture_app",
    "github_activity": "capture_app",
    "chatgpt_file_ingestion": "owner_import", "demo_browser_file": "owner_import", "demo_journal_file": "owner_import",
    "imessage": "native_origin", "signal": "native_origin", "voxterm_transcripts": "native_origin",
    "demo_email_file": "native_origin", "demo_messenger_file": "native_origin",
    "canonical_address_book": "no_family", "calendar_stub": "no_family", "gdrive_files": "no_family",
    "notion_pages": "no_family", "gcal_events": "no_family", "demo_contacts_file": "no_family",
    "demo_financial_file": "no_family", "demo_places_file": "no_family", "demo_resume_file": "no_family",
    "demo_calendar_file": "no_family", "youtube_transcripts": "no_family",
}


# --- every source declares a method ------------------------------------------------------------------

def test_every_bundled_source_declares_how_its_rows_prove_out():
    declared = source_proof.declared()
    undeclared = sorted(source_id for source_id, method in declared.items() if method is None)
    assert not undeclared, (
        f"{undeclared} declare no proof method. Sharing is a primary feature: decide in "
        "permissions_v2/source_proof.py how this source's rows prove they are the owner's own (or that its "
        "table is not one sharing reads), then add it to DECLARED here.")
    assert set(declared.values()) <= source_proof.METHODS
    assert declared == DECLARED


def test_a_source_in_a_family_or_door_nobody_decided_has_no_method():
    class Unknown:
        canonical_group_id, delivery = "voice_memos", "local_sync"

    class NewDoor:
        canonical_group_id, delivery = "journal", "local_sync"

    assert source_proof.method_of(Unknown) is None
    assert source_proof.method_of(NewDoor) is None      # a journal the node reads itself is a new decision
    assert source_proof.method("no-such-source") is None


def test_no_push_or_upload_door_accepts_a_source_the_node_reads_itself():
    """What lets a reader's unnamed rows count: the app_ingest, pusher and import doors all ask these two."""
    readers = [d for d in BUNDLED_REGISTRY.values() if source_proof.method_of(d) == source_proof.NODE_READER]
    assert len(readers) == 3
    for definition in readers:
        assert definition.delivery == "local_sync"
        assert not accepts_app_ingest(definition) and not is_file_delivery(definition), definition.source_id


def test_no_channel_can_name_a_reader_as_its_app():
    class Principal:
        def __init__(self, channel, client_id):
            self.cls, self.channel, self.client_id = "owner_app", channel, client_id

    assert node_reader_app_id(READER_SOURCE) == NODE_READER_APP_PREFIX + READER_SOURCE
    for channel in ("cp_relay", "local_pusher"):
        assert writer_app_for_principal(Principal(channel, "grow-app")) == "grow-app"
        assert writer_app_for_principal(Principal(channel, node_reader_app_id(READER_SOURCE))) is None
        assert writer_app_for_principal(Principal(channel, "Topos-Node-Reader:codex_sessions")) is None


# --- the node's own reader ---------------------------------------------------------------------------

def _install(conn, source: str, *, dataset: str = DATASET, active: int = 1, status: str = "active") -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS source_runtime_installs (
        install_id TEXT PRIMARY KEY, scope_key TEXT, source_id TEXT, version_id TEXT, status TEXT, is_active INTEGER,
        source_definition_json TEXT, source_version_row_json TEXT, failure_reason TEXT, created_at TEXT, updated_at TEXT)""")
    count = conn.execute("SELECT COUNT(*) FROM source_runtime_installs").fetchone()[0]
    scope = json.dumps({"user_id": OWNER, "topos_id": RESOURCE, "device_id": "*", "dataset_id": dataset})
    conn.execute("INSERT INTO source_runtime_installs (install_id, scope_key, source_id, version_id, status, is_active, "
                 "source_definition_json) VALUES (?,?,?,?,?,?,?)",
                 (f"install-{count}", scope, source, "v1", status, active,
                  json.dumps({"source_id": source, "posture": "mixed"})))
    conn.commit()


async def _reader_row(conn, message_id: str, *, named: bool = True, role: str = "user", dataset: str = DATASET,
                      source: str = READER_SOURCE, content: str = PROMPT) -> None:
    """A transcript row as the sync lane leaves it: the owner class, the reader's name (or, before the reader
    named itself, none), and the dataset of the install it wrote through."""
    await _capture(message_id, content, role=role, thread=f"thread-{message_id}")
    conversation = conn.execute("SELECT conversation_id FROM ai_chat_messages WHERE message_id=?",
                                (message_id,)).fetchone()[0]
    conn.execute("UPDATE ai_chat_conversations SET source_id=? WHERE conversation_id=?", (source, conversation))
    conn.execute("UPDATE ai_chat_messages SET source_id=?, writer_class='owner_app', writer_app_id=?, "
                 "writer_dataset_id=? WHERE message_id=?",
                 (source, node_reader_app_id(source) if named else None, dataset, message_id))
    conn.commit()


def _proven(conn, message_id: str, *, source_id: str = "chatgpt_ui_conversation") -> bool:
    """The resolver's own answer; a row it refuses to load at all (its posture is unknown) is not proven either."""
    try:
        return _resolver_proven(conn, message_id, source_id=source_id)
    except PolicyError:
        return False


def _source_check_code(conn, message_id: str, *, source_id: str):
    """What the automatic review's gate says of this row: None when it would go on to the review model."""
    resolver = _resolver(conn)
    identity = _identity(resolver, message_id, source_id)
    try:
        _source_checks(resolver, conn, identity, resolver._load(conn, identity))
    except PolicyError as exc:
        return exc.code
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [True, False], ids=["named", "before-the-reader-named-itself"])
async def test_a_prompt_the_nodes_reader_wrote_is_the_owners_with_no_receipt(db, named):
    _install(db, READER_SOURCE)
    await _reader_row(db, "m-prompt", named=named)
    await _reader_row(db, "m-reply", named=named, role="assistant", content="Here is the patch you asked for.")
    assert _proven(db, "m-prompt", source_id=READER_SOURCE)
    assert _source_check_code(db, "m-prompt", source_id=READER_SOURCE) is None
    assert not _proven(db, "m-reply", source_id=READER_SOURCE)        # an assistant's reply is never the owner's


@pytest.mark.asyncio
async def test_a_reader_row_needs_the_sources_one_live_install_and_its_dataset(db):
    await _reader_row(db, "m-off")
    assert not _proven(db, "m-off", source_id=READER_SOURCE)          # never turned on: no install
    _install(db, READER_SOURCE)
    assert _proven(db, "m-off", source_id=READER_SOURCE)
    await _reader_row(db, "m-elsewhere", dataset=f"{OWNER}:topos:other")
    assert not _proven(db, "m-elsewhere", source_id=READER_SOURCE)    # written through another dataset
    db.execute("UPDATE source_runtime_installs SET is_active=0, status='rolled_back'")
    db.commit()
    assert not _proven(db, "m-off", source_id=READER_SOURCE)          # turned off: the statement is withdrawn


@pytest.mark.asyncio
async def test_a_reader_row_from_any_other_writer_proves_nothing(db):
    _install(db, READER_SOURCE)
    await _reader_row(db, "m-app")
    for writer_class, app in (("owner_app", "some-app"), ("cp_relay", None), ("third_party", None),
                              ("owner_automation", None), ("local_legacy", None), (None, None),
                              ("owner_app", node_reader_app_id("codex_sessions"))):
        db.execute("UPDATE ai_chat_messages SET writer_class=?, writer_app_id=? WHERE message_id='m-app'",
                   (writer_class, app))
        db.commit()
        assert not _proven(db, "m-app", source_id=READER_SOURCE), (writer_class, app)


@pytest.mark.asyncio
async def test_the_reader_rule_never_reaches_a_capture_source(db, monkeypatch):
    """The owner socket still names no capture app: an unnamed owner write to a pushed source proves nothing."""
    from tests.permissions_v2.test_ai_chat_capture_provenance import SOURCE
    _install(db, SOURCE)
    await _capture("m-socket")
    db.execute("UPDATE ai_chat_messages SET writer_app_id=NULL, writer_dataset_id=? WHERE message_id='m-socket'",
               (DATASET,))
    db.commit()
    assert not _proven(db, "m-socket")
    db.execute("UPDATE ai_chat_messages SET writer_app_id=? WHERE message_id='m-socket'", (node_reader_app_id(SOURCE),))
    db.commit()
    assert not _proven(db, "m-socket")


@pytest.mark.asyncio
async def test_the_switch_restores_the_rule_before_dr_81(db, monkeypatch):
    _install(db, READER_SOURCE)
    await _reader_row(db, "m-prompt")
    monkeypatch.setenv(SWITCH, "false")
    assert not _proven(db, "m-prompt", source_id=READER_SOURCE)
    assert _source_check_code(db, "m-prompt", source_id=READER_SOURCE) == "native_owner_provenance_unavailable"
    assert source_proof.default_capture_apps(JOURNAL_SOURCE) == frozenset()


# --- a first-party capture app on its own source -----------------------------------------------------

@pytest.fixture()
def journal(tmp_path):
    from topos.storage.db.migrations import apply_all_migrations
    conn = sqlite3.connect(str(tmp_path / "journal.db"))
    apply_all_migrations(conn)
    conn.commit()
    yield conn
    conn.close()


def _entry(conn, entry_id: str, *, source: str = JOURNAL_SOURCE, writer_class="owner_app", app=JOURNAL_APP,
           dataset=DATASET) -> dict:
    conn.execute("INSERT OR REPLACE INTO journal_entries (entry_id, entry_at, content, source_id, writer_class, "
                 "writer_app_id, writer_dataset_id) VALUES (?,?,?,?,?,?,?)",
                 (entry_id, "2026-11-20T10:00:00", "Walked the long way home and sketched the plan.", source,
                  writer_class, app, dataset))
    conn.commit()
    cursor = conn.execute("SELECT * FROM journal_entries WHERE entry_id=?", (entry_id,))
    return dict(zip([c[0] for c in cursor.description], cursor.fetchone()))


def _journal_proven(conn, row: dict) -> bool:
    return cr.proven(conn, owner_id=OWNER, table="journal_entries", identity_source_id=row["source_id"], row=row)


def test_a_first_party_apps_stamped_entry_is_the_owners_with_no_receipt(journal):
    _install(journal, JOURNAL_SOURCE)
    row = _entry(journal, "e-1")
    assert not cr.installed(journal)                                  # no receipt exists at all
    assert _journal_proven(journal, row)
    assert cr.proven_rows(journal, owner_id=OWNER, table="journal_entries", source_id=JOURNAL_SOURCE,
                          rows=[row]) == frozenset({"e-1"})


def test_the_default_is_the_pair_never_the_app_alone_or_the_source_alone(journal):
    _install(journal, JOURNAL_SOURCE)
    _install(journal, "time_log")
    assert not _journal_proven(journal, _entry(journal, "e-other-app", app="some-journal-app"))
    assert not _journal_proven(journal, _entry(journal, "e-other-source", source="time_log"))
    assert not _journal_proven(journal, _entry(journal, "e-no-app", app=None))                 # the owner socket
    assert not _journal_proven(journal, _entry(journal, "e-relay", writer_class="cp_relay"))    # a grantee's write
    assert not _journal_proven(journal, _entry(journal, "e-elsewhere", dataset=f"{OWNER}:topos:other"))
    assert not _journal_proven(journal, _entry(journal, "e-unstamped", writer_class=None, app=None, dataset=None))


def test_an_install_is_still_what_binds_the_rows_to_the_owner(journal):
    row = _entry(journal, "e-1")
    assert not _journal_proven(journal, row)                          # the source was never turned on
    _install(journal, JOURNAL_SOURCE)
    assert _journal_proven(journal, row)
    _install(journal, JOURNAL_SOURCE, dataset=f"{OWNER}:topos:second")
    assert not _journal_proven(journal, row)                          # two live installs: which dataset is unknown


def test_the_capture_lists_own_pairs_add_to_the_first_party_ones(journal, monkeypatch):
    assert source_proof.default_capture_apps(JOURNAL_SOURCE) == frozenset({JOURNAL_APP})
    assert source_proof.default_capture_apps("browser_visits") == frozenset({"browser-history-plugin"})
    assert source_proof.default_capture_apps("time_log") == frozenset()
    monkeypatch.setenv(switches.OWNER_CAPTURE_APP_IDS.name, "bare-app, my-log-app:time_log")
    assert source_proof.default_capture_apps("time_log") == frozenset({"my-log-app"})          # a bare app adds nothing
    assert source_proof.default_capture_apps(JOURNAL_SOURCE) == frozenset({JOURNAL_APP})


def test_an_export_import_takes_no_default_app(journal):
    """An export is imported, never captured: no app's stamp proves an AI-chat export row, listed or not."""
    assert cr.default_apps(journal, owner_id=OWNER, table="ai_chat_messages",
                           source_id="chatgpt_ui_conversation") == frozenset()
    assert cr.capture_apps(journal, owner_id=OWNER, table="ai_chat_messages",
                           source_id="chatgpt_ui_conversation") == frozenset()


def test_the_owners_not_mine_outlasts_the_default_and_a_later_mine_restores_it(journal):
    assert source_proof.DECISIONS == ownership.DECISIONS
    _install(journal, JOURNAL_SOURCE)
    row = _entry(journal, "e-1")
    listed = {app["app_id"]: app for app in ownership.listing(journal, owner_id=OWNER, resource_id=RESOURCE)["apps"]}
    assert listed[JOURNAL_APP]["state"] == "yours" and listed[JOURNAL_APP]["preview_digest"] is None

    refused = ownership.confirm(journal, owner_id=OWNER, resource_id=RESOURCE, item_type="app", item_id=JOURNAL_APP,
                                decision="not_mine", preview_digest=None, now=100)
    journal.commit()
    assert refused == {"state": "not_yours", "receipt_id": None}
    assert not _journal_proven(journal, row)
    listed = {app["app_id"]: app for app in ownership.listing(journal, owner_id=OWNER, resource_id=RESOURCE)["apps"]}
    assert listed[JOURNAL_APP]["state"] == "not_yours" and listed[JOURNAL_APP]["preview_digest"]

    result = ownership.confirm(journal, owner_id=OWNER, resource_id=RESOURCE, item_type="app", item_id=JOURNAL_APP,
                               decision="mine", preview_digest=listed[JOURNAL_APP]["preview_digest"], now=200)
    journal.commit()
    assert result["state"] == "yours" and result["receipt_id"]
    assert _journal_proven(journal, row)                              # the owner's receipt, not the default


def test_withdrawing_a_receipt_from_a_first_party_app_turns_its_default_off(journal):
    _install(journal, JOURNAL_SOURCE)
    row = _entry(journal, "e-1")
    preview = cr.preview(journal, owner_id=OWNER, table="journal_entries", source_id=JOURNAL_SOURCE, app_id=JOURNAL_APP)
    receipt = cr.attest(journal, owner_id=OWNER, table="journal_entries", source_id=JOURNAL_SOURCE, app_id=JOURNAL_APP,
                        preview_digest=preview["preview_digest"], confirm=True)
    journal.commit()
    assert _journal_proven(journal, row)
    cr.revoke(journal, owner_id=OWNER, receipt_id=receipt["receipt_id"])
    journal.commit()
    assert not _journal_proven(journal, row)                          # withdrawing is the owner's "stop"
    assert cr.withdrawn_apps(journal, owner_id="owner-uuid-9", table="journal_entries",
                             source_id=JOURNAL_SOURCE) == frozenset()


def test_another_owners_not_mine_changes_nothing(journal):
    _install(journal, JOURNAL_SOURCE)
    row = _entry(journal, "e-1")
    ownership._install_decisions(journal)
    journal.execute(f"INSERT INTO {ownership.DECISIONS} (decision_id, owner_id, item_type, canonical_table, source_id, "
                    "app_id, decision, decided_at) VALUES ('own-9', 'owner-uuid-9', 'app', 'journal_entries', NULL, ?, "
                    "'not_mine', 100)", (JOURNAL_APP,))
    journal.commit()
    assert _journal_proven(journal, row)


def test_the_readers_rows_are_not_listed_as_an_app(journal):
    from topos.storage.canonical.ai_chat import CanonicalTablesManager
    from topos.storage.db.migrations import apply_all_migrations
    CanonicalTablesManager(journal)
    apply_all_migrations(journal)
    journal.execute("INSERT INTO ai_chat_messages (message_id, conversation_id, source_id, sender_type, content, "
                    "event_at, writer_class, writer_app_id) VALUES ('m-1', 'c-1', ?, 'human', 'x', "
                    "'2026-11-20T10:00:00', 'owner_app', ?)",
                    (READER_SOURCE, node_reader_app_id(READER_SOURCE)))
    journal.commit()
    assert ownership._stamped(journal) == {}


# --- the catch-up re-checks rows already on the node as soon as the rule is on -------------------------

def test_the_rule_moves_the_proof_digest_so_rows_already_on_the_node_are_rechecked_at_once(journal, monkeypatch):
    """Without this, turning the default on proved rows already on the node with nothing the catch-up watches
    moving (no receipt, no install, no ingest), so they waited for the next nightly full pass (02:00-06:00 local).
    Found live on 3 Dec 2026: the upgraded node's last full pass had run that morning."""
    from topos.permissions_v2.refresh_loop import proof_digest
    _install(journal, JOURNAL_SOURCE)
    _entry(journal, "e-1")
    on = proof_digest(journal, owner_id=OWNER)
    monkeypatch.setenv(SWITCH, "false")
    off = proof_digest(journal, owner_id=OWNER)
    assert on != off                                   # an upgrade with the default on starts a full pass

    # The owner's "not mine" moves it too: rows that proved by the default no longer do.
    monkeypatch.delenv(SWITCH)
    ownership.confirm(journal, owner_id=OWNER, resource_id=RESOURCE, item_type="app", item_id=JOURNAL_APP,
                      decision="not_mine", preview_digest=None, now=100)
    journal.commit()
    assert proof_digest(journal, owner_id=OWNER) not in (on, off)

    # So does a capture-list pair, which adds an app to a source's default.
    declined = proof_digest(journal, owner_id=OWNER)
    monkeypatch.setenv(switches.OWNER_CAPTURE_APP_IDS.name, "chatgpt-shadow-extension,journal-helper:grow_journal")
    assert proof_digest(journal, owner_id=OWNER) != declined


def test_with_the_default_off_the_digest_keeps_the_bytes_it_had(journal, monkeypatch):
    """A node that turns the default off must not start a full pass for it: the old digest, byte for byte."""
    import hashlib
    from topos.permissions_v2 import refresh_loop
    _install(journal, JOURNAL_SOURCE)
    monkeypatch.setenv(SWITCH, "false")
    monkeypatch.setattr(source_proof, "digest_inputs", lambda *a, **k: (_ for _ in ()).throw(AssertionError("read")))
    off = refresh_loop.proof_digest(journal, owner_id=OWNER)
    assert len(off) == len(hashlib.sha256().hexdigest())
