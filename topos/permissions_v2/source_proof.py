"""Proof of origin by default: how each source's rows prove they are the owner's own (DR-81).

Sharing releases only what the owner wrote, so every row must prove where it came from before the
review model ever reads it (``message_evidence._source_checks``). Until this module, that proof was
a separate owner step per source: a receipt naming one app id, a standing statement, a signed
export. No screen offered those steps, a renamed app silently fell out of its receipt, and the
node's own readers of the coding tools had no proof path at all. New rows of every source but one
capture app were withheld at this gate, with nothing shown to the owner.

Owner ruling of 3 Dec 2026 (DR-81): turning a source on is the owner's statement that the rows its
own reader or app writes are the owner's own. Proof comes with every source, by default.

**Every source declares a method** (:func:`method`), decided by how its bytes arrive and which
canonical family they land in. A delivery and family this table does not name has no method, and
``tests/permissions_v2/test_source_proof_default.py`` fails the build on a bundled source without
one, so a new source cannot ship with no answer to "how do its rows prove out?".

- ``node_reader``: the node itself reads the owner's local files (the coding-tool transcripts). A
  row counts when the node's reader lane wrote it into the dataset of the source's one live install
  (:func:`reader_proven`). The reader names itself on the rows it writes
  (``writer_class.node_reader_app_id``); rows it wrote before it did so carry no app, and count the
  same way, because no push or upload door accepts a ``local_sync`` source (pinned by the same
  test) and an owner-socket write comes from the same place the reader's folder does: a process
  running as the owner on the owner's machine.
- ``capture_app``: an app the owner attached pushes the rows. A row counts when its door recorded
  ``owner_app`` with that app's name, into the install's dataset, and the app is one of the
  source's capture apps: the first-party pairs the control plane stamps under its rule C
  (:data:`FIRST_PARTY_PAIRS`, mirroring ``OWNER_CAPTURE_APP_DEFAULT``), or one a live owner
  receipt names. An app the owner called "not mine" loses the default (:func:`declined_apps`). The stamp is made only for the owner's own request from that app on that source,
  so it already says what the receipt was repeating.
- ``owner_import``: the owner's own file upload, recorded by the import door (unchanged).
- ``native_origin``: person-to-person messages. Other people's words sit in the same tables, so a
  row needs a link to the owner's own sent message (iMessage: the standing statement over the
  owner's Messages accounts, ``imessage_standing.py``). Unchanged here; its statement still has to
  be made once, on a screen that lists the accounts.
- ``no_family``: the source's table is not one sharing reads as the owner's words (contacts,
  calendar, documents, ...). Declared, so the gap is a decision and not an accident.

**What this never does.** It decides provenance only. Role (an assistant's reply is never the
owner's), Off-limits, sensitivity, copies, consent, the grant's own sources, domains and window all
run where they ran. A grantee's write, a third party, the owner's automation, an unstamped relay
write and an owner-socket write to a capture source still prove nothing. Turning a source off
(no live install) withdraws the proof for its rows.

``TOPOS_PERMISSIONS_V2_SOURCE_PROOF_DEFAULT=false`` restores the rule of 1.5.62: only receipts and
the OD-39 app list count.
"""
from __future__ import annotations

from typing import Any, Optional

from . import switches

NODE_READER = "node_reader"
CAPTURE_APP = "capture_app"
OWNER_IMPORT = "owner_import"
NATIVE_ORIGIN = "native_origin"
NO_FAMILY = "no_family"
METHODS = frozenset({NODE_READER, CAPTURE_APP, OWNER_IMPORT, NATIVE_ORIGIN, NO_FAMILY})

#: Canonical groups whose rows sharing reads as the owner's own words or activity, by the door they arrive through.
_BY_DOOR = {
    "ai_messages": {"local_sync": NODE_READER, "client_push": CAPTURE_APP, "owner_ui": CAPTURE_APP,
                    "owner_upload": OWNER_IMPORT},
    "journal": {"client_push": CAPTURE_APP, "owner_ui": CAPTURE_APP, "owner_upload": OWNER_IMPORT},
    "activity": {"client_push": CAPTURE_APP, "owner_ui": CAPTURE_APP, "owner_upload": OWNER_IMPORT},
}
#: Person-to-person messages: every door needs the native link (see the module docstring).
_NATIVE_GROUPS = frozenset({"conversations"})
#: Groups no sharing family reads as the owner's words today. A group in neither set has no method.
_NO_FAMILY_GROUPS = frozenset({"contacts", "schedule", "documents", "financial", "places", "profile", "transcripts"})


def enabled(env=None) -> bool:
    return bool(switches.value(switches.SOURCE_PROOF_DEFAULT, env))


def method_of(definition: Any) -> Optional[str]:
    """The proof method this source definition's rows use, or None when nothing declares one."""
    group = str(getattr(definition, "canonical_group_id", "") or "").strip()
    delivery = str(getattr(definition, "delivery", "") or "").strip()
    if group in _NATIVE_GROUPS:
        return NATIVE_ORIGIN
    if group in _NO_FAMILY_GROUPS:
        return NO_FAMILY
    return _BY_DOOR.get(group, {}).get(delivery)


def method(source_id: Any) -> Optional[str]:
    """The proof method of a bundled source, by id; None for an unknown id or an undeclared source."""
    from topos.sources.registry import BUNDLED_REGISTRY

    found = BUNDLED_REGISTRY.get(source_id) if isinstance(source_id, str) and source_id else None
    return method_of(found) if found is not None else None


#: The first-party capture apps, each on the source it captures for its owner: the control plane's
#: ``OWNER_CAPTURE_APP_DEFAULT`` (``control_plane/config.py``), pair for pair. The control plane stamps a row
#: ``owner_app`` with the app's name only for these pairs (its rule C), and only for the owner's own request.
FIRST_PARTY_PAIRS = (
    ("chatgpt-shadow-extension", "chatgpt_ui_conversation"),
    ("grow-app", "grow_journal"),
    ("browser-history-plugin", "browser_visits"),
    ("browser-history-plugin", "browser_events"),
)


def default_capture_apps(source_id: Any, env=None) -> frozenset:
    """Apps whose stamped rows of this source count with no receipt (DR-81). Empty with the default off.

    The first-party pairs for the source, plus any ``app:source`` entry for it on the node's capture list
    (``TOPOS_OWNER_CAPTURE_APP_IDS``, for a control plane whose own list was extended). A bare entry on that
    list names no source, so it adds nothing here (it keeps its OD-39 meaning in ``ai_chat_capture``).
    """
    if not isinstance(source_id, str) or not source_id or not enabled(env):
        return frozenset()
    apps = {app for app, source in FIRST_PARTY_PAIRS if source == source_id}
    for part in switches.entries(switches.OWNER_CAPTURE_APP_IDS, env):
        app, colon, source = (piece.strip() for piece in str(part).partition(":"))
        if app and colon and source == source_id:
            apps.add(app)
    return frozenset(apps)


#: ``ownership.DECISIONS``: the owner's "not mine" answers (a test pins the two names equal).
DECISIONS = "share_ownership_decisions"


def declined_apps(conn, *, owner_id: str, table: str) -> frozenset:
    """Apps this owner said "not mine" about for this table (``ownership.confirm``). Their default is off.

    A later "mine" is a receipt, which counts on its own; the decision row stays, so only the default is lost.
    """
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (DECISIONS,)).fetchone() is None:
        return frozenset()
    return frozenset(r[0] for r in conn.execute(
        f"SELECT app_id FROM {DECISIONS} WHERE owner_id=? AND item_type='app' AND canonical_table=? "
        "AND decision='not_mine' AND app_id IS NOT NULL", (owner_id, table)))


def digest_inputs(conn, *, owner_id: str) -> list:
    """What proof by default rests on, for the catch-up's proof digest (``refresh_loop.proof_digest``).

    The rule itself (so turning it on is a change that re-checks every row already on the node at once, instead of
    at the next nightly pass), the first-party pairs, the capture list's ``app:source`` entries, and this owner's
    "not mine" answers. The caller adds it only while the default is on, so a node with it off keeps its bytes.
    """
    entries = sorted(str(part).strip() for part in switches.entries(switches.OWNER_CAPTURE_APP_IDS) if ":" in str(part))
    declined: list = []
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (DECISIONS,)).fetchone() is not None:
        declined = [list(r) for r in conn.execute(
            f"SELECT canonical_table, app_id FROM {DECISIONS} WHERE owner_id=? AND item_type='app' "
            "AND decision='not_mine' AND app_id IS NOT NULL ORDER BY canonical_table, app_id", (owner_id,))]
    return ["dr81/v1", sorted(list(pair) for pair in FIRST_PARTY_PAIRS), entries, declined]


def reader_proven(conn, *, owner_id: str, row: dict) -> bool:
    """True for a row the node's own reader of this source wrote into the source's one live install.

    The caller has checked what the family adds (for AI chat: a user-role row, the identity's source and
    the parent conversation bound to this owner). Here: the source is a bundled one the node reads
    itself, the row carries the owner class with the reader's name or none, and it was written into the
    dataset the owner's one live install of that source is scoped to. No live install, or two, proves
    nothing: the source is not on, or the node cannot say which dataset the reader wrote through.
    """
    from ..features.provenance.writer_class import WRITER_OWNER_APP, node_reader_app_id, normalize_writer_class
    from .ai_chat_capture import install_dataset

    source_id = row.get("source_id")
    if not enabled() or method(source_id) != NODE_READER:
        return False
    if normalize_writer_class(row.get("writer_class")) != WRITER_OWNER_APP:
        return False
    if row.get("writer_app_id") not in (None, node_reader_app_id(source_id)):
        return False
    dataset = install_dataset(conn, owner_id=owner_id, source_id=source_id)
    return dataset is not None and row.get("writer_dataset_id") == dataset


def declared() -> dict:
    """source_id -> method for every bundled source (None where nothing declares one). For tests and reports."""
    from topos.sources.registry import BUNDLED_REGISTRY

    return {source_id: method_of(definition) for source_id, definition in sorted(BUNDLED_REGISTRY.items())}
