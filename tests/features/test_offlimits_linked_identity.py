"""Linked entities carry the same Off-limits setting, and the owner's card says why sharing treats one as Off-limits.

The owner's principle (10 Dec 2026): linking says two entities are the same, perhaps under a few names, so they are
treated as the same. What this holds:

  (a) `effective_off_limits`, on the owner's entity detail only (DR-18): whether the share closure reaches the entity
      and the first way it does, from the closure a share builds: on the list; linked (a merge record, one of its own
      bound names); or a whole name it shares with something Off-limits, naming which.
  (b) `merge_entity_pair(keep_off_limits=True)`: a merge across the protection boundary goes ahead, the merged entity
      is Off-limits, and the entry gains the other side's names in the same transaction. Without the flag it refuses,
      as before.
  (c) a same-name entity is offered "link it" (a merge that keeps Off-limits) only into a live entity of its own kind.
      Nothing here offers a way out of the name match.

Every name here is invented.
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from topos.features.entities.consolidation import merge_entity_pair
from topos.features.entities.reads import get_entity_detail
from topos.features.entities.resolver import EntityResolver
from topos.features.lifecycle.blackhole import BlackholeStore
from topos.features.lifecycle.blackhole_guard import BlackholeGuard, CallerClass, owner_ui_guard
from topos.features.lifecycle.derived_scrub import is_entity_protected
from topos.permissions_v2.canonical import PolicyError
from topos.permissions_v2.entity_boundary import EntityBoundary, effective_off_limits
from topos.permissions_v2.protection_clock import TOMBSTONES_SQL
from topos.storage.db.migrations import apply_all_migrations


@pytest.fixture()
def conn(tmp_path):
    c = sqlite3.connect(str(tmp_path / "linked.db"))
    apply_all_migrations(c)
    c.execute(TOMBSTONES_SQL)   # what the node's start makes (the protection clock); the merge makes it on demand
    c.commit()
    yield c
    c.close()


def mint(conn, name, kind="person", aliases=()):
    entity_id = EntityResolver(conn)._create_entity(name, kind)
    if aliases:
        conn.execute("UPDATE entities SET aliases_json=? WHERE entity_id=?", (json.dumps(list(aliases)), entity_id))
    conn.commit()
    return entity_id


def protect(conn, entity_ref):
    return BlackholeStore(conn).blackhole_entity(entity_ref=entity_ref)


def entry_of(conn, entity_id):
    return BlackholeStore(conn).get(entity_id)


# ------------------------------------------------------------------------------------------------- (a) the card says why


def test_nothing_on_the_list_is_never_off_limits(conn):
    plain = mint(conn, "Orrin Talvace")
    assert effective_off_limits(conn, plain) == {"effective": False, "listed": False}


def test_an_entity_on_the_list_says_so(conn):
    listed = mint(conn, "Maribel Quoss")
    record = protect(conn, listed)
    found = effective_off_limits(conn, listed)
    assert found["effective"] is True and found["listed"] is True and found["reason"] == "listed"
    assert found["entry"]["entry_id"] == record["blackhole_id"] and found["entry"]["entity_id"] == listed


def test_a_same_name_entity_is_off_limits_and_names_the_entry(conn):
    """The incident's shape: one entity on the list, another with the same whole name that is not. Sharing withholds
    both; the card used to say 'not Off-limits' for the second."""
    listed = mint(conn, "Lantern Hollow", kind="work_of_art")
    twin = mint(conn, "Lantern Hollow", kind="work_of_art")
    record = protect(conn, listed)
    assert twin in EntityBoundary(conn).ids                       # what a share withholds
    found = effective_off_limits(conn, twin)
    assert found["effective"] is True and found["listed"] is False
    assert found["reason"] == "same_name" and found["name"] == "Lantern Hollow"
    assert found["via"]["kind"] == "entry" and found["via"]["entity_id"] == listed
    assert found["entry"]["entry_id"] == record["blackhole_id"] and found["steps"] == 1
    # (c) the same kind: the card may offer to link it into the listed entity
    assert found["link"] == {"entity_id": listed, "entity_type": "work_of_art", "name": "Lantern Hollow"}
    assert "link_refused" not in found


def test_a_same_name_entity_of_another_kind_is_never_offered_a_link(conn):
    """The node merges only like with like, so a product that shares a work's name is told why, not offered a link."""
    listed = mint(conn, "Lantern Hollow", kind="work_of_art")
    product = mint(conn, "Lantern Hollow", kind="product")
    protect(conn, listed)
    found = effective_off_limits(conn, product)
    assert found["reason"] == "same_name" and found["link_refused"] == "different_kind"
    assert "link" not in found and found["via"]["entity_type"] == "work_of_art"


def test_one_of_its_own_bound_names_links_it(conn):
    listed = mint(conn, "Pellam Royce")
    bound = mint(conn, "P. Royce Studio", kind="person", aliases=["Pellam Royce"])
    protect(conn, listed)
    found = effective_off_limits(conn, bound)
    assert found["reason"] == "alias" and found["name"] == "Pellam Royce"
    assert "link" not in found and "link_refused" not in found      # (c) is for a shared whole name only


def test_a_merge_record_links_the_entity_it_was_merged_into(conn):
    """An entry made by name before its entity existed, and that name since merged away into another entity."""
    survivor = mint(conn, "Dovren Ashgrove")
    conn.execute("INSERT INTO entity_merge_tombstones VALUES('ent_gone',?,'Kestrel Fane','[]','[]','2026-12-01')",
                 (survivor,))
    conn.commit()
    protect(conn, "Kestrel Fane")                                   # no entity carries this name any more
    found = effective_off_limits(conn, survivor)
    assert found["reason"] == "merged" and found["via"]["kind"] == "merge"
    assert found["via"]["name"] == "Kestrel Fane" and found["via"]["entity_id"] == survivor


def test_a_chain_names_the_neighbour_and_the_entry_it_starts_from(conn):
    """A product that shares the listed name and learned an alias, and a third entity named by that alias."""
    listed = mint(conn, "Wrenfield", kind="organization")
    product = mint(conn, "Wrenfield", kind="product", aliases=["the Wrenfield Kit"])
    third = mint(conn, "The Wrenfield Kit", kind="product")
    record = protect(conn, listed)
    found = effective_off_limits(conn, third)
    assert found["reason"] == "same_name" and found["steps"] == 2
    assert found["via"]["kind"] == "entity" and found["via"]["entity_id"] == product
    assert found["via"]["listed"] is False
    assert found["entry"]["entry_id"] == record["blackhole_id"]
    assert found["link"]["entity_id"] == product                    # same kind as its neighbour


def test_a_spelling_seen_in_the_records_of_a_listed_entity_reaches_its_namesake(conn):
    listed = mint(conn, "Ysolde Marrow")
    conn.execute("INSERT INTO entity_mentions (mention_id, entity_id, record_id, source_id, surface_text, confidence,"
                 " created_at) VALUES ('m1', ?, 'rec1', 'src', 'Ysa Marrow', 0.9, '2026-11-02')", (listed,))
    namesake = mint(conn, "Ysa Marrow")
    conn.commit()
    protect(conn, listed)
    found = effective_off_limits(conn, namesake)
    assert found["reason"] == "same_name" and found["via"]["how"] == "mention"
    assert found["via"]["entity_id"] == listed


def test_the_explanation_changes_nothing_a_share_reads(conn):
    """`explain` is a record kept beside the closure: same ids, terms, parts and revision as every share builds."""
    listed = mint(conn, "Lantern Hollow", kind="work_of_art")
    mint(conn, "Lantern Hollow", kind="product", aliases=["the Lantern Hollow App"])
    protect(conn, listed)
    plain, traced = EntityBoundary(conn), EntityBoundary(conn, explain=True)
    assert (plain.ids, plain.terms, plain.name_parts, plain.revision) == \
           (traced.ids, traced.terms, traced.name_parts, traced.revision)
    with pytest.raises(PolicyError):
        plain.explain(listed)                                       # only a boundary built to explain answers


def test_a_list_that_cannot_be_read_says_so_and_never_raises(conn):
    listed = mint(conn, "Maribel Quoss")
    protect(conn, listed)
    conn.execute("DROP TABLE entities")
    assert effective_off_limits(conn, listed) == {"effective": None, "listed": None, "unavailable": True}
    assert not conn.in_transaction


def test_only_the_owner_reads_the_effective_state(conn):
    """DR-18: Off-limits is hidden from every non-owner path, so another caller's detail has no such key at all."""
    listed = mint(conn, "Lantern Hollow", kind="work_of_art")
    twin = mint(conn, "Lantern Hollow", kind="product")
    protect(conn, listed)
    owner = get_entity_detail(conn, twin, guard=owner_ui_guard(conn))
    assert owner["off_limits"]["reason"] == "same_name"
    for caller in (CallerClass.UNKNOWN, CallerClass.GRANTEE):
        other = get_entity_detail(conn, twin, guard=BlackholeGuard(conn, caller_class=caller))
        assert other is None or "off_limits" not in other
        assert get_entity_detail(conn, listed, guard=BlackholeGuard(conn, caller_class=caller)) is None


# --------------------------------------------------------------------------------------- (b) merge and keep Off-limits


def test_a_merge_across_the_boundary_still_refuses_without_the_flag(conn):
    listed = mint(conn, "Corvin Hale")
    plain = mint(conn, "C. Hale")
    protect(conn, listed)
    for keep, absorb in ((listed, plain), (plain, listed)):
        with pytest.raises(ValueError, match="black-holed"):
            merge_entity_pair(conn, keep, absorb)
    assert {r[0] for r in conn.execute("SELECT entity_id FROM entities")} >= {listed, plain}


def test_merge_into_the_listed_entity_keeps_it_off_limits_and_its_entry_gains_the_names(conn):
    listed = mint(conn, "Corvin Hale")
    plain = mint(conn, "C. Hale", aliases=["Corvy"])
    record = protect(conn, listed)
    out = merge_entity_pair(conn, listed, plain, keep_off_limits=True)
    assert out["kept"] == listed and out["already_merged"] is False
    entry = entry_of(conn, record["blackhole_id"])
    assert entry["entity_id"] == listed and {"c. hale", "corvy"} <= set(entry["aliases"])
    assert is_entity_protected(conn, listed)
    [followed] = out["off_limits"]["entries"]
    assert followed["entry_id"] == record["blackhole_id"] and followed["grew"] is True
    assert followed["notification_id"]                              # told before the clean-up ran (D4)
    assert followed["rebuild"]["entity_ref"] == record["blackhole_id"]
    assert effective_off_limits(conn, listed)["listed"] is True


def test_merge_of_the_listed_entity_into_another_moves_its_entry_onto_the_survivor(conn):
    listed = mint(conn, "Corvin Hale")
    plain = mint(conn, "Corvin H.")
    record = protect(conn, listed)
    merge_entity_pair(conn, plain, listed, keep_off_limits=True)
    entry = entry_of(conn, record["blackhole_id"])
    assert entry["entity_id"] == plain and "corvin h." in entry["aliases"]
    assert is_entity_protected(conn, plain)
    assert plain in EntityBoundary(conn).ids
    assert effective_off_limits(conn, plain)["reason"] == "listed"


def test_the_flag_changes_nothing_when_neither_side_is_listed(conn):
    keep, absorb = mint(conn, "Anselm Peary"), mint(conn, "A. Peary")
    out = merge_entity_pair(conn, keep, absorb, keep_off_limits=True)
    assert "off_limits" not in out and not BlackholeStore(conn).list()


def test_a_same_name_entity_links_into_the_listed_one_and_the_list_keeps_its_subject(conn):
    """(c): "this is the same thing: link it" merges the namesake INTO the entity the entry names."""
    listed = mint(conn, "Lantern Hollow", kind="work_of_art")
    twin = mint(conn, "Lantern Hollow", kind="work_of_art", aliases=["Hollow Lantern"])
    record = protect(conn, listed)
    link = effective_off_limits(conn, twin)["link"]
    merge_entity_pair(conn, link["entity_id"], twin, keep_off_limits=True)
    entry = entry_of(conn, record["blackhole_id"])
    assert entry["entity_id"] == listed and "hollow lantern" in entry["aliases"]
    assert conn.execute("SELECT COUNT(*) FROM entities WHERE entity_id=?", (twin,)).fetchone()[0] == 0


def test_a_failure_part_way_leaves_neither_the_merge_nor_the_entry_changed(conn, monkeypatch):
    listed = mint(conn, "Corvin Hale")
    plain = mint(conn, "C. Hale")
    record = protect(conn, listed)

    def broken(self, **_):
        raise RuntimeError("disk said no")

    monkeypatch.setattr(BlackholeStore, "follow_merge", broken)
    with pytest.raises(RuntimeError):
        merge_entity_pair(conn, listed, plain, keep_off_limits=True)
    assert conn.execute("SELECT COUNT(*) FROM entities WHERE entity_id=?", (plain,)).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM entity_mentions WHERE entity_id=?", (listed,)).fetchone()[0] == 0
    assert entry_of(conn, record["blackhole_id"])["aliases"] == record["aliases"]


def test_an_entry_carried_and_waiting_keeps_waiting_and_owes_no_clean_up(conn):
    listed = mint(conn, "Corvin Hale")
    plain = mint(conn, "C. Hale")
    BlackholeStore(conn).blackhole_entity(entity_ref=listed, carried=True)
    record = entry_of(conn, listed)
    assert record["carried_waiting"] is True
    out = merge_entity_pair(conn, listed, plain, keep_off_limits=True)
    [followed] = out["off_limits"]["entries"]
    assert followed["grew"] is True and followed["notification_id"] is None and "rebuild" not in followed
    entry = entry_of(conn, record["blackhole_id"])
    assert entry["carried_waiting"] is True and "c. hale" in entry["carried_waiting_aliases"]


# ------------------------------------------------------------------------------------------- the doors read a real yes


@pytest.mark.asyncio
@pytest.mark.parametrize("flag, kept", [(True, True), ("true", False), (1, False), (None, False), (False, False)])
async def test_the_relay_door_keeps_off_limits_only_on_a_real_true(monkeypatch, flag, kept):
    from topos.core.handlers import signal_features

    seen = {}

    async def direct(fn, *args, **kwargs):
        seen.update(kwargs, fn=fn)
        return {"kept": "ent_keep"}

    monkeypatch.setattr(signal_features, "run_db_write", direct)
    payload = {"entity_id": "ent_keep", "absorb_entity_id": "ent_absorb", "keep_off_limits": flag}
    out = await signal_features.handle_signal_entity_merge({"id": "req-1", "payload": payload})
    assert out["status"] == "ok" and seen["fn"] is merge_entity_pair and seen["keep_off_limits"] is kept


def test_the_http_door_takes_only_a_boolean():
    from pydantic import ValidationError

    from topos.api.signal import EntityMergeBody

    assert EntityMergeBody(absorb_entity_id="ent_absorb").keep_off_limits is False
    assert EntityMergeBody(absorb_entity_id="ent_absorb", keep_off_limits=True).keep_off_limits is True
    for loose in ("true", 1, "yes"):
        with pytest.raises(ValidationError):
            EntityMergeBody(absorb_entity_id="ent_absorb", keep_off_limits=loose)
