"""Only a person's names withhold word by word, and a word that is never a name is never a part (DR-82).

The closure reaches every entity that shares a protected whole name, and every word of three letters or more in the
names and aliases of those entities was a name part. One alias the resolver learned from one chat message, "the
<name> App" on a product that shares a protected work's name, made "the" and "app" parts. A part withholds where it
is written capitalised, and a three-letter part through its pet-name forms ("they", "them") in any case, so every
answer on the node was withheld.

The owner's ruling of 9 Dec 2026: "only people's names word by word". So:
  - a person's names (and an entity whose kind is not known) give parts, as before;
  - any other kind (a product, an organisation, a work) withholds on a whole name or alias only; a name of one word is
    whole and keeps its part;
  - in a person's names too, the article and a few connectives (NEVER_NAME_PARTS) are never parts: a learned alias
    such as "the Landlord" must not make "The" a name.
A given name that is also an English word ("Will", "May", "Can") stays a part, so the fix cannot drift into a
stop-word list. Every name here is invented.
"""
import sqlite3

import pytest

from topos.permissions_v2.entity_boundary import (EntityBoundary, NEVER_NAME_PARTS, name_parts, short_name_words,
                                                  word_by_word, worded)
from tests.permissions_v2.test_entity_boundary import install_context
from tests.permissions_v2.test_evidence import corpus, decision, edit, payload, attest, owner  # noqa: F401

ORDINARY = [
    "The owner works on the control plane.",
    "The plan moved to Friday.",
    "This week they shipped the release.",
    "That is what they are working on.",
    "With the new tools, they work faster.",
    "From the start, they planned it.",
    "And then they rested.",
    "For now the work is paused.",
    "The App Store review passed.",
]


def boundary_of(corpus):
    conn = sqlite3.connect(corpus[0].path)
    return conn, EntityBoundary(conn)


def with_product(corpus, entity_type="product"):
    """The protected person of `install_context`, and an entity with the same whole name that the resolver gave the
    alias "the Mara Example App": the closure reaches it by name and reads its alias."""
    install_context(corpus)
    edit(corpus, "INSERT INTO entities(entity_id,entity_type,canonical_name,normalized_name,aliases_json) "
        "VALUES('same-name-product',?,'Mara Example','mara example','[\"the Mara Example App\"]')", (entity_type,))
    return corpus


@pytest.fixture
def learned_alias_corpus(corpus):
    return with_product(corpus)


@pytest.fixture
def person_alias_corpus(corpus):
    """The protected person, with an alias the resolver could learn for a person: "the Landlord"."""
    install_context(corpus)
    edit(corpus, "UPDATE entities SET aliases_json='[\"M.E.\", \"the Landlord\"]' WHERE entity_id='protected-entity'")
    return corpus


def test_a_products_alias_gives_no_part(learned_alias_corpus):
    conn, boundary = boundary_of(learned_alias_corpus)
    with conn:
        assert "same-name-product" in boundary.ids                 # the case is the closure's, not a test's
        assert {"the", "app"}.isdisjoint(boundary.name_parts)
        assert boundary.name_parts == {"mara", "example"}           # the person's parts, as before
        assert "themaraexampleapp" in boundary.terms                # the whole alias is still a term


@pytest.mark.parametrize("text", ORDINARY)
def test_a_products_alias_withholds_no_ordinary_sentence(learned_alias_corpus, text):
    conn, boundary = boundary_of(learned_alias_corpus)
    with conn:
        assert not boundary.mentions_protected(text)


@pytest.mark.parametrize("text", ["Mara called.", "Example called.", "The Mara Example App shipped.",
                                  "They met Mara Example."])
def test_the_protected_name_still_withholds(learned_alias_corpus, text):
    conn, boundary = boundary_of(learned_alias_corpus)
    with conn:
        assert boundary.mentions_protected(text)


def test_a_message_that_opens_with_the_is_released(learned_alias_corpus):
    edit(learned_alias_corpus, "UPDATE conversation_messages SET content='The plan moved to Friday.'")
    assert decision(learned_alias_corpus).verdict == "qualified"
    edit(learned_alias_corpus, "UPDATE conversation_messages SET content='The plan moved, Mara said.'")
    assert decision(learned_alias_corpus).verdict == "withheld"


@pytest.mark.parametrize("unknown", ["", "  "])   # the column is NOT NULL; `word_by_word(None)` is pinned below
def test_an_entity_of_no_known_kind_is_read_as_a_person(corpus, unknown):
    with_product(corpus, unknown)
    conn, boundary = boundary_of(corpus)
    with conn:
        assert "app" in boundary.name_parts                         # the reading that withholds more
        assert "the" not in boundary.name_parts                     # never a name, whoever it belongs to
        assert boundary.mentions_protected("The App shipped.")
        assert not boundary.mentions_protected("The plan moved to Friday.")


def test_a_persons_learned_alias_keeps_its_name_word_but_not_the(person_alias_corpus):
    conn, boundary = boundary_of(person_alias_corpus)
    with conn:
        assert "landlord" in boundary.name_parts and "the" not in boundary.name_parts
        assert boundary.mentions_protected("Landlord called.")
        for text in ORDINARY[:8]:
            assert not boundary.mentions_protected(text), text


def test_an_organisation_on_off_limits_withholds_on_its_whole_name_only(corpus):
    install_context(corpus)
    edit(corpus, "INSERT INTO entities(entity_id,entity_type,canonical_name,normalized_name,aliases_json) "
        "VALUES('protected-org','org','Harbor Lantern Works','harbor lantern works','[\"Lanternworks\"]')")
    edit(corpus, "INSERT INTO entity_blackholes(blackhole_id,entity_id,normalized_name,canonical_name,aliases_json,"
        "rebuild_state) VALUES('bh-org','protected-org','harbor lantern works','Harbor Lantern Works',"
        "'[\"Lanternworks\"]','complete')")
    conn, boundary = boundary_of(corpus)
    with conn:
        assert {"harbor", "lantern", "works"}.isdisjoint(boundary.name_parts)
        assert "lanternworks" in boundary.name_parts                # a one-word name is whole: it keeps its part
        assert not boundary.mentions_protected("Harbor tours start at noon.")
        assert not boundary.mentions_protected("The Lantern Festival was busy.")
        assert boundary.mentions_protected("Harbor Lantern Works called.")
        assert boundary.mentions_protected("Lanternworks called.")
        assert boundary.mentions_protected("Mara called.")          # the person on the list still word by word


def test_word_by_word_is_for_people_and_unknown_kinds():
    assert word_by_word("person") and word_by_word(" Person ") and word_by_word(None) and word_by_word("")
    assert not any(map(word_by_word, ["product", "org", "work_of_art", "place", "goal", "topic"]))
    assert worded(["the Mara Example App", "Pinocchia"], "product") == ["Pinocchia"]
    assert worded(["the Mara Example App"], "person") == ["the Mara Example App"]


def test_never_name_parts_leave_the_part_sets():
    assert name_parts("the Mara Example App") == {"mara", "example", "app"}
    assert name_parts("Friends of the Park and Garden") == {"friends", "park", "garden"}
    assert "the" not in short_name_words("the Mara Example App")
    assert short_name_words("the Mara Example App") == {"app"}


@pytest.mark.parametrize("name", ["Will Example", "May Example", "Can Example", "Bill Example"])
def test_a_given_name_that_is_also_an_english_word_stays_a_part(corpus, name):
    """A stop-word list would release these: "will", "can" and "bill" are on the usual English lists, and
    `_FUNCTION_WORDS` (the genitive rule's list) holds "will", "may" and "can"."""
    install_context(corpus)
    first = name.split()[0]
    edit(corpus, "UPDATE entities SET canonical_name=?, normalized_name=?, aliases_json='[]' "
        "WHERE entity_id='protected-entity'", (name, name.lower()))
    edit(corpus, "UPDATE entity_blackholes SET canonical_name=?, normalized_name=?, aliases_json='[]'",
         (name, name.lower()))
    conn, boundary = boundary_of(corpus)
    with conn:
        assert first.lower() in boundary.name_parts
        assert boundary.mentions_protected(f"{first} called yesterday.")


def test_no_never_name_part_is_a_given_name_the_parts_must_keep():
    assert NEVER_NAME_PARTS.isdisjoint({"will", "may", "can", "bill", "van", "von", "der", "den", "del", "des", "las",
                                        "los"})
    assert all(len(word) >= 3 and word.isascii() and word.isalpha() for word in NEVER_NAME_PARTS)
