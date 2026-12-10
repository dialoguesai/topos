"""A mark never moves an Off-limits entry off a live entity it protects (10 Dec 2026).

protects: `entity_blackholes` keeps one entry per normalized name, and `BlackholeStore.blackhole_entity` finds the
entry a mark reaches by the NAME the marked entity resolves to. Marking a second entity with the same whole name as
an entry (the graph card's Off-limits switch on that entity, or re-adding the name) reached that entry, answered
`already_blackholed` and re-pointed its `entity_id` to the second entity. The first entity, still alive, then lost
its id-level protection (`derived_scrub.is_entity_protected`, every id join), and nothing told the owner. The owner's
rule: a merge or a mark must never drop protection.

Now:
  - a mark by the id of another live entity of that name is refused with words that name the entry and point at
    linking (merge and keep Off-limits), and nothing is written, on the store and on the owner's door;
  - a mark by the name is that entry and keeps the entity it protects, whichever entity of the name the lookup
    finds first;
  - an entry with no entity, or one whose entity is gone, still binds the marked entity, as before;
  - an owner split that would mint a new entity under such a name is refused and rolled back whole.
Every name here is invented.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

import topos.core.handlers as hub
import topos.core.state as state_mod
from topos.core.handlers.signal_features import handle_signal_blackhole_entity
from topos.features.lifecycle.blackhole import BlackholeStore, SameNameEntryError, blackholed_entity_ids
from topos.features.lifecycle.derived_scrub import is_entity_protected
from topos.storage.db import write_gate
from topos.storage.db.migrations import apply_all_migrations

pytestmark = pytest.mark.public

NAME = "Lantern Atlas"
PRODUCT, ARTWORK = "ent-lantern-product", "ent-lantern-artwork"


@pytest.fixture()
def conn(tmp_path):
    c = sqlite3.connect(str(tmp_path / "canonical.db"), check_same_thread=False)
    apply_all_migrations(c)
    yield c
    c.close()


def _entity(c, entity_id, entity_type, aliases=(), name=NAME):
    c.execute("INSERT INTO entities (entity_id, entity_type, canonical_name, normalized_name, aliases_json) "
              "VALUES (?, ?, ?, ?, ?)", (entity_id, entity_type, name, name.lower(), json.dumps(list(aliases))))
    c.commit()


def _two_of_one_name(c):
    """The product and the work of art share one whole name; each has a name of its own besides."""
    seeds = [(PRODUCT, "product", ["Atlas Lamp"]), (ARTWORK, "work_of_art", ["The Atlas Canvas"])]
    for entity_id, entity_type, aliases in seeds:
        _entity(c, entity_id, entity_type, aliases)


def _entries(c):
    return [dict(zip(("blackhole_id", "entity_id", "normalized_name", "aliases_json", "processing_tier", "note",
                      "rebuild_state", "updated_at"), row))
            for row in c.execute("SELECT blackhole_id, entity_id, normalized_name, aliases_json, processing_tier, "
                                 "note, rebuild_state, updated_at FROM entity_blackholes")]


def _notices(c):
    return c.execute("SELECT COUNT(*) FROM blackhole_notifications").fetchone()[0]


# ------------------------------------------------------------------ the store


def test_marking_a_same_name_entity_by_its_id_is_refused_and_moves_nothing(conn):
    """The regression. Before: the second mark answered `already_blackholed`, the entry's entity_id became the work
    of art's, and the product (still in the graph) was no longer protected by id."""
    _two_of_one_name(conn)
    store = BlackholeStore(conn)
    entry = store.blackhole_entity(entity_ref=PRODUCT, processing_tier="local_only", note="the owner's own")
    before, notices = _entries(conn), _notices(conn)

    with pytest.raises(SameNameEntryError) as refused:
        store.blackhole_entity(entity_ref=ARTWORK)

    assert isinstance(refused.value, ValueError)                    # each owner door answers 400 with its words
    assert refused.value.blackhole_id == entry["blackhole_id"] and refused.value.entity_id == PRODUCT
    words = str(refused.value)
    assert entry["blackhole_id"] in words and NAME in words and "link them" in words
    assert "Nothing changed" in words
    assert _entries(conn) == before                                 # not the entity, tier, note, names or time
    assert _notices(conn) == notices
    assert is_entity_protected(conn, PRODUCT)
    assert blackholed_entity_ids(conn) == {PRODUCT}
    assert store.get(PRODUCT)["blackhole_id"] == entry["blackhole_id"]
    # The work of art is still withheld by the name it shares with the entry: nothing here released it.
    assert store.is_blackholed(NAME) and NAME.lower() in store.blackholed_name_terms()


@pytest.mark.parametrize("protected, own_alias, other_alias",
                         [(PRODUCT, "atlas lamp", "the atlas canvas"), (ARTWORK, "the atlas canvas", "atlas lamp")],
                         ids=["lookup_finds_the_protected_one", "lookup_finds_the_other_one"])
def test_marking_the_name_again_keeps_the_entity_the_entry_protects(conn, protected, own_alias, other_alias):
    """Re-adding the name resolves it to the first entity of the name the lookup finds (the name index orders a tie
    by entity type: the product). Before: when the entry protected the work of art, it moved to the product and
    took the product's names. Now the name reaches the entry, which keeps its entity and that entity's names; the
    mark still tightens the tier and sets the note."""
    _two_of_one_name(conn)
    store = BlackholeStore(conn)
    entry = store.blackhole_entity(entity_ref=protected)

    again = store.blackhole_entity(entity_ref=NAME, processing_tier="local_only", note="by name")

    assert again["already_blackholed"] is True and again["blackhole_id"] == entry["blackhole_id"]
    assert again["entity_id"] == protected
    assert (again["processing_tier"], again["note"]) == ("local_only", "by name")
    assert own_alias in again["aliases"] and other_alias not in again["aliases"]
    assert is_entity_protected(conn, protected) and blackholed_entity_ids(conn) == {protected}


def test_marking_the_protected_entity_again_is_unchanged(conn):
    _two_of_one_name(conn)
    store = BlackholeStore(conn)
    entry = store.blackhole_entity(entity_ref=PRODUCT)
    again = store.blackhole_entity(entity_ref=PRODUCT, processing_tier="local_only")
    assert again["already_blackholed"] is True and again["blackhole_id"] == entry["blackhole_id"]
    assert (again["entity_id"], again["processing_tier"]) == (PRODUCT, "local_only")


def test_an_entry_whose_entity_is_gone_still_follows_the_live_one(conn):
    """The repair `rebind_dead_entity_ids` makes, made by the mark too: nothing to keep protecting, so the entry
    binds the entity that carries its name now."""
    _two_of_one_name(conn)
    store = BlackholeStore(conn)
    entry = store.blackhole_entity(entity_ref=PRODUCT)
    conn.execute("DELETE FROM entities WHERE entity_id=?", (PRODUCT,))
    conn.commit()

    again = store.blackhole_entity(entity_ref=ARTWORK)

    assert again["already_blackholed"] is True and again["blackhole_id"] == entry["blackhole_id"]
    assert again["entity_id"] == ARTWORK and blackholed_entity_ids(conn) == {ARTWORK}


def test_an_entry_made_before_any_entity_binds_the_marked_one(conn):
    store = BlackholeStore(conn)
    entry = store.blackhole_entity(entity_ref=NAME)
    assert entry["entity_id"] == ""
    _entity(conn, ARTWORK, "work_of_art")

    again = store.blackhole_entity(entity_ref=ARTWORK)

    assert again["already_blackholed"] is True and again["entity_id"] == ARTWORK


def test_an_entity_of_another_name_is_not_touched_by_the_rule(conn):
    _two_of_one_name(conn)
    _entity(conn, "ent-orrin", "person", name="Orrin Vale")
    store = BlackholeStore(conn)
    store.blackhole_entity(entity_ref=PRODUCT)
    made = store.blackhole_entity(entity_ref="ent-orrin")
    assert made["already_blackholed"] is False and made["entity_id"] == "ent-orrin"
    assert blackholed_entity_ids(conn) == {PRODUCT, "ent-orrin"}


# ------------------------------------------------------------ the owner's door


@pytest.fixture
def door(conn, monkeypatch):
    monkeypatch.setattr(hub, "get_db_connection", lambda: conn)
    monkeypatch.setattr(state_mod, "get_db_connection", lambda: conn)
    monkeypatch.setattr(state_mod, "close_thread_db_connection", lambda: None)
    write_gate.reset_loop_warning_state()
    return conn


@pytest.mark.asyncio
async def test_the_owners_switch_on_the_same_name_entity_answers_why_and_writes_nothing(door):
    """The graph card's Off-limits switch on the work of art (`signal_blackhole_entity` with its id): a 400 whose
    words name the entry and point at linking, no clean-up run, the entry still on the product."""
    _two_of_one_name(door)
    store = BlackholeStore(door)
    entry = await asyncio.to_thread(store.blackhole_entity, entity_ref=PRODUCT)
    before, notices = _entries(door), _notices(door)

    answer = await handle_signal_blackhole_entity({"id": "req-1", "type": "signal_blackhole_entity",
                                                  "payload": {"entity_id": ARTWORK}})

    assert answer["status"] == "error" and answer["code"] == 400
    assert entry["blackhole_id"] in answer["error"] and "link them" in answer["error"]
    assert _entries(door) == before and _notices(door) == notices
    assert is_entity_protected(door, PRODUCT)


# ------------------------------------------------------------------ the split


def test_a_split_that_would_mint_an_entity_under_an_entry_of_another_is_refused_whole(conn):
    """`consolidation.split_surface` marks the entity it mints when the source is protected. Minted under a name
    that is already an entry protecting another live entity, that mark used to take the entry over. Now the split
    is refused and rolls back: no new entity, every mention where it was, each entry on its own entity."""
    from topos.features.entities.consolidation import split_surface

    _two_of_one_name(conn)
    _entity(conn, "ent-orrin", "person", name="Orrin Vale")
    for number in range(2):
        conn.execute("INSERT INTO entity_mentions (mention_id, entity_id, record_id, source_id, surface_text, "
                     "confidence, created_at) VALUES (?, 'ent-orrin', ?, 'src', ?, 0.9, '2026-06-01')",
                     (f"m{number}", f"rec-{number}", NAME))
    conn.commit()
    store = BlackholeStore(conn)
    store.blackhole_entity(entity_ref=PRODUCT)
    store.blackhole_entity(entity_ref="ent-orrin")
    entities, before = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0], _entries(conn)

    with pytest.raises(SameNameEntryError):
        split_surface(conn, "ent-orrin", NAME)

    assert conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0] == entities
    assert {row[0] for row in conn.execute("SELECT entity_id FROM entity_mentions")} == {"ent-orrin"}
    assert _entries(conn) == before
    assert blackholed_entity_ids(conn) == {PRODUCT, "ent-orrin"}


# ------------------------------------------------------------ the carry step


def test_the_carry_step_adds_to_a_same_name_entry_and_never_reaches_the_refusal(conn):
    """The upgrade's carry step marks a contact by its linked entity. A refusal there would count the contact as
    failed, and a failed step holds every share read on the node (`contact_excludes.owed`). It finds an entry by the
    entity's own name first (`_carry_one`), so a contact linked to the work of art gains the product's entry: names
    only, waiting, the entry still on the product."""
    from topos.features.lifecycle.contact_excludes import carry_contact_excludes
    from topos.permissions_v2.protection_clock import TOMBSTONES_SQL
    from topos.storage.canonical import ConversationsTablesManager

    conn.execute(TOMBSTONES_SQL)
    manager = ConversationsTablesManager(conn)
    manager.ensure_tables()
    conn.execute("INSERT INTO contacts (contact_id, dataset_id, source_id, display_name) "
                 "VALUES ('contact-studio', 'dataset-1', 'messages-source', 'Atlas Studio')")
    conn.commit()
    manager.update_contact_sharing_policy(dataset_id="dataset-1", contact_id="contact-studio", sharing_policy={
        "name_visibility": "normal", "row_visibility": "exclude_from_grants"})
    _two_of_one_name(conn)
    conn.execute("UPDATE entities SET contact_id='contact-studio', mention_count=3 WHERE entity_id=?", (ARTWORK,))
    conn.commit()
    entry = BlackholeStore(conn).blackhole_entity(entity_ref=PRODUCT)

    out = carry_contact_excludes(conn)

    assert out["failed"] == 0 and out["carried"] == 0 and out["already_off_limits"] == 1
    assert [row["blackhole_id"] for row in _entries(conn)] == [entry["blackhole_id"]]
    assert blackholed_entity_ids(conn) == {PRODUCT}
    assert "atlas studio" in BlackholeStore(conn).get(PRODUCT)["aliases"]
