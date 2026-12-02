"""A pin on everything a share index's basis binds besides the share's own state.

A share index answers only while its stored basis equals the one computed now (``search_index.basis_of``,
``SearchIndexService._current``). Part of that basis is the share's own state (its ids, generations, policy hash,
the protection clock, the Off-limits closure). The rest is fixed by the code a release ships: the index format, the
member-vector rule, the review guard's version, the rubrics' and the model's revisions, the fact catalogs, the
closure's revision contract.

When a release changes one of those, EVERY index built before it is stale at the node's next start: each share is
refused until its index has been rebuilt, one at a time (20 to 283 s each on a large node, measured 30 Nov 2026).
That is correct, and it must never be softened. It should also never be a surprise: on a node that is started on
demand, those rebuilds land in front of whoever started it.

So a change here has to be made on purpose. If one of these tests fails:

1. decide whether the change is meant;
2. if it is, update ``PINNED`` (or ``BASIS_FIELDS``) below, and say in ``CHANGELOG.md``, under the release, that
   share indexes are rebuilt at the first start after it.

This file pins values. It does not change what an index is judged by.
"""
from __future__ import annotations

import re
from pathlib import Path

from topos.permissions_v2 import (automatic_message_review, entity_boundary, expanded_facts, index_review_guard,
                                  inferred_facts, interest_review, protection_clock, search_index, selective_facts)

MESSAGE = ("a value every share index's basis binds has changed. Every index built before this change is stale at "
           "the next start and is rebuilt, one share at a time, with the share refused meanwhile. If that is meant, "
           "update the pin in tests/topos/test_index_basis_pin.py and note in CHANGELOG.md that share indexes are "
           "rebuilt at the first start after this release.")

PINNED = {
    "format": "topos-p2c-index/v1",
    "member_vectors": "text-hash/194",
    "review_guard_version": "member-review-guard/v1",
    "automatic_rubric_revision": "b87796fa7aa564729e7b413870290b02782f56cf961e8f3045f6ec88f347ddec",
    "automatic_model_revision": "203e30078279db51132b9e026ceb7bb21330e5b1af67ef190671b375c9770404",
    "journal_entry_rubric_revision": "272acca23d790095b24aa077b4f0a2e250677d975e3bd6a62a75c3ba67d424b3",
    "interest_rubric_revision": "6c4c3ec101de073d76448767f66946d1024b8a6b5d408d0a7329bbcc6b4d008b",
    "inferred_facts_version": "inferred-fact-guards/v1c",
    "selective_facts_catalog": "a09987c6fbfd1442e92ec485c9ca8c0e6bcfab32a222cf482f875af3191136ba",
    "expanded_facts_catalog": "9a4e7675d4a1e708f8706361a7807dafb93bbe3f67f864dde439f98620876070",
    "entity_boundary_version": "node-observed-entity-boundary/v11",
    "entity_boundary_revision_contract": "protected-closure/v4",
    "protection_clock_contract": 4,
}

#: Every field a basis can carry: the ones ``basis_of`` always sets, and the ones a build adds by the share's kind.
BASIS_FIELDS = {
    "format", "grant_id", "assignment_id", "grant_generation", "assignment_generation", "policy_hash",
    "protection_revision", "clock_id", "clock_generation", "entity_boundary_revision", "member_vectors",
    "selective_facts_revision", "message_review_revision", "review_guard_version", "opt_out_revision",
    "automatic_rubric_revision", "automatic_rubric_revisions", "automatic_model_revision",
}


def current() -> dict:
    contract = re.search(r'"revision_contract":\s*"([^"]+)"', Path(entity_boundary.__file__).read_text("utf-8"))
    return {
        "format": search_index.FORMAT,
        "member_vectors": search_index.MEMBER_VECTORS,
        "review_guard_version": index_review_guard.VERSION,
        "automatic_rubric_revision": automatic_message_review.rubric_revision(),
        "automatic_model_revision": automatic_message_review.MODEL_REVISION,
        "journal_entry_rubric_revision": automatic_message_review.rubric_revision_for("journal_entries"),
        "interest_rubric_revision": interest_review.rubric_revision(),
        "inferred_facts_version": inferred_facts.VERSION,
        "selective_facts_catalog": selective_facts.CATALOG_DIGEST,
        "expanded_facts_catalog": expanded_facts.CATALOG_DIGEST,
        "entity_boundary_version": entity_boundary.VERSION,
        "entity_boundary_revision_contract": contract.group(1) if contract else None,
        "protection_clock_contract": protection_clock.CONTRACT_VERSION,
    }


def test_every_value_a_basis_binds_is_the_pinned_one():
    now = current()
    moved = {name: (PINNED.get(name), now.get(name)) for name in sorted(set(PINNED) | set(now))
             if PINNED.get(name) != now.get(name)}
    assert not moved, f"{MESSAGE} Moved (pinned, now): {moved}"


def test_a_basis_carries_exactly_the_pinned_fields():
    authority = type("Authority", (), dict.fromkeys(
        ("grant_id", "assignment_id", "grant_generation", "assignment_generation", "policy_hash",
         "protection_revision"), "x"))()
    always = set(search_index.basis_of(authority, clock=("clock", 1), boundary_revision="revision"))
    source = Path(search_index.__file__).read_text("utf-8")
    added = set(re.findall(r"""\b(?:basis|expected)\[['"]([a-z_]+)['"]\]\s*=""", source))
    from_family = set(search_index._family_rubric_basis.__code__.co_consts) & {"automatic_rubric_revisions"}
    found = always | added | from_family
    assert found == BASIS_FIELDS, (f"{MESSAGE} A basis field was added or removed: "
                                   f"new {sorted(found - BASIS_FIELDS)}, gone {sorted(BASIS_FIELDS - found)}")


def test_the_pin_reads_the_real_values():
    """A pin that compared a constant with itself would pass for ever (a vacuous test). These are read from the
    modules that own them, and the file-derived ones are hashes of files the package ships."""
    now = current()
    assert all(value is not None for value in now.values())
    for name in ("automatic_rubric_revision", "journal_entry_rubric_revision", "interest_rubric_revision",
                 "automatic_model_revision", "selective_facts_catalog", "expanded_facts_catalog"):
        assert re.fullmatch(r"[0-9a-f]{64}", now[name]), name
    assert now["format"] in Path(search_index.__file__).read_text("utf-8")
