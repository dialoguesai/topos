"""A word that is never a name is never a protected name part.

The closure reaches every entity that shares a protected whole name, and every word of three letters or more in the
names and aliases of those entities becomes a name part. One alias the resolver learned from one chat message, "the
<name> App" on a product that shares a protected work's name, made "the" a part. A part withholds where it is written
capitalised, and a three-letter part through its pet-name forms ("they", "them") in any case, so every answer on the
node was withheld. These tests stop that alias (or any
alias written with an article or a connective) from blacking out a node again. They also pin the other side: a given
name that is also an English word ("Will", "May") stays a part, so the fix cannot drift into a stop-word list.
"""
import sqlite3

import pytest

from topos.permissions_v2.entity_boundary import EntityBoundary, NEVER_NAME_PARTS, name_parts, short_name_words
from tests.permissions_v2.test_entity_boundary import install_context
from tests.permissions_v2.test_evidence import corpus, decision, edit, payload, attest, owner  # noqa: F401


@pytest.fixture
def learned_alias_corpus(corpus):
    """The protected person of `install_context`, and a product with the same whole name that the resolver gave the
    alias "the Mara Example App": the closure reaches the product by name and reads its alias."""
    install_context(corpus)
    edit(corpus, "INSERT INTO entities(entity_id,entity_type,canonical_name,normalized_name,aliases_json) "
        "VALUES('same-name-product','product','Mara Example','mara example','[\"the Mara Example App\"]')")
    return corpus


def boundary_of(corpus):
    conn = sqlite3.connect(corpus[0].path)
    return conn, EntityBoundary(conn)


def test_the_learned_alias_reaches_the_product(learned_alias_corpus):
    conn, boundary = boundary_of(learned_alias_corpus)
    with conn:
        assert "same-name-product" in boundary.ids                 # the case below is the closure's, not a test's
        assert "app" in boundary.name_parts                         # a common noun stays a part (an open question)


@pytest.mark.parametrize("text", [
    "The owner works on the control plane.",
    "The plan moved to Friday.",
    "This week they shipped the release.",
    "That is what they are working on.",
    "With the new tools, they work faster.",
    "From the start, they planned it.",
    "And then they rested.",
    "For now the work is paused.",
])
def test_an_article_or_connective_in_an_alias_withholds_nothing(learned_alias_corpus, text):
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


def test_never_name_parts_leave_the_part_sets():
    assert name_parts("the Mara Example App") == {"mara", "example", "app"}
    assert name_parts("Friends of the Park and Garden") == {"friends", "park", "garden"}
    assert "the" not in short_name_words("the Mara Example App")
    assert short_name_words("the Mara Example App") == {"app"}


@pytest.mark.parametrize("name", ["Will Example", "May Example", "Can Example"])
def test_a_given_name_that_is_also_an_english_word_stays_a_part(corpus, name):
    """`_FUNCTION_WORDS` (the genitive rule's list) holds "will", "may" and "can": it is not the list to filter with."""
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
    assert NEVER_NAME_PARTS.isdisjoint({"will", "may", "can", "van", "von", "der", "den", "del", "des", "las", "los"})
    assert all(len(word) >= 3 and word.isascii() and word.isalpha() for word in NEVER_NAME_PARTS)
