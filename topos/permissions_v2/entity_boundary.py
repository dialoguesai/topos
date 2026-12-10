"""Snapshot-local Off-limits veto for the registered fact/message family.

This checks observed identities, complete stored text surfaces and contact-linked
conversation context. It is NOT semantic entity coverage or an NER absence proof.
Indirect references with no recorded/name/contact association remain a residual
of this contract. Missing schemas, malformed JSON and unbounded context withhold.
No recipient or model can supply this object, its terms or its context.

Journal rows (NAME_PART_TABLES) are also matched on each PART of a protected person's names and aliases
(a whole word of three letters or more, under the normalisation the whole-term scan applies). The OD-58
held-out check (30 Sep) planted 57 named, aliased, possessive, invisible-character, punctuated and
column-only references and every one was withheld; the one bare-first-name row and the one bare-last-name
row were released, because a whole-name term is one skeleton and a bare part is never equal to it. Private
writing fails closed there. Messages and AI-chat rows keep whole-term matching: their rubric reads a
conversation's context, and a bare first name in a message is the classifier's `protected_content` call,
not this veto's; nothing here widens them. A name part that is also an ordinary word over-withholds journal
entries; that is accepted for this family and `name_part_match_only` lets the census count it under the
unchanged `entity_protected` code. One-edit misspellings remain a residual (4 of 4 released).
Since v4 a name word of two or three letters also withholds through its pet-name forms there (short_variants:
"Zeb" as "Zebby", "Jo" as "Joey"; WS0, 1 Oct): a two-letter word only through its forms, never bare or repeated
("Ma" is not "mama"), and not at all when it has no vowel (a title such as "Dr").
Since v8 (N6, decision D7) every kind is read with the parts of a protected name and all the forms the boundary knows,
not only a journal row: a message, an AI-chat turn, a goal, a fact, a relationship, an interest visit and every
derived text a share can release (the OD-58 split above, whole terms for messages, is withdrawn). One difference
stays, measured on a copy of the owner's node: outside a journal row a BARE part withholds where it is written
capitalised (as a name), because a part that is also an ordinary word written in lower case is that word there (on
that copy 665 of the 692 owner messages the uniform rule would have newly withheld held a part only that way); every
form of a part withholds exactly as in a journal row. A journal row, an interest label and an inferred fact's value
kept the v3 rule (a bare part anywhere) until v11.

Since v11 (owner ruling of 20 Nov 2026) a journal row, an interest label and an inferred fact's value withhold on a
WHOLE protected name or alias only, in any case and in every variation the whole-term reading reads (spacing,
punctuation, invisible and look-alike characters, a short alias's pet-name forms); one word of a longer name, in any
case or form, is not a match there. This withdraws the v3 part rule above for those families, and with it the
OD-58 catch of a bare first or last name: the owner accepted that residual. Messages and every other kind keep v8.
"""
from __future__ import annotations

import contextlib
import contextvars
import copy
import functools
import hashlib
import html
import json
import re
import sqlite3
import threading
import unicodedata
from collections import defaultdict, deque

from .canonical import PolicyError, Rows, digest, digest_stream
from .common_given_names import GIVEN_NAMES
from .english_short_words import WORDS_2_3, WORDS_4, WORDS_ENDING_S_3_4

# v3 (candidate 10, OD-58): journal rows also match each part of a protected name (name_parts). v4 (Lane P): a short
# term also matches its pet-name and inflected forms (short_variants), and a word split by an apostrophe letter or
# stretched by a repeated letter, or a form whose last letter is doubled, reads as the word (text_hits). v3 has run on
# the owner's node, so the merged rule is v4 and every index built against v3 re-qualifies. v5 (Lane P2): a short term
# also matches its inflected forms (inflected_forms: Slavic case endings and diminutives, a possessive written without
# its apostrophe) where the token is written as a proper noun in running text (proper_tokens). v6 (Lane P3): a short
# name that is not itself an English word (english_short_words) is a name wherever it is written, so its forms also
# withhold where written capitalised but not as a proper noun (a sentence's first word, capitals in prose), and it
# takes Finnish, Dutch, Basque, Yiddish and Korean endings and a doubled first syllable (named_forms); every
# default-ignorable code point is read through (normalized), and text carrying a Unicode tag character withholds
# outright (TAG_CHARACTERS). v7 (Lane P4): every text is also read transliterated from Cyrillic and Greek, with
# look-alike letters folded and with digits and symbols inside a word read as letters (_readings), and a short name
# that is not an English word also takes Hungarian, Turkish, Baltic, Greek, Romanian, Icelandic and Estonian endings.
# v8 (N6, D7): the name rule and the forms reach every kind (every table and derived text), a name in another script counts in its
# Latin transliteration, short names take the endings two independent blind sets still found released whole on 2 Oct
# (45 cases: Finnish -n, Baltic, Romanian, Icelandic, Slavic possessive adjectives, Greek, Italian and Iberian
# diminutives, Hungarian family plurals, Dutch, Basque, Japanese honorifics), a long name takes its endings and stem
# changes (_v8_long), a journal's people column is read as names only, a word broken by a hyphen at a line end is read
# whole, and an Off-limits name equal to a contact's handle or id protects that contact. Matching only widens.
# v9 (1.5.1, BL-126): a letters-only identifier of 8+ letters is also read as consecutive whole words, a long name
# part's possessive with no apostrophe opening a sentence is a genitive, and a name part in a script written without
# spaces is a part from two characters and found anywhere in a run. Matching only widens.
# v10 (1.5.4, BL-172): the ten short-form classes the IF-6 set-6 re-run still released whole on 1.5.3 (lane FG): more
# readings (Latin look-alikes, a right-to-left override undone, spaced letters closed up, a three-character leet word,
# ё as "yo", katakana and Hangul in Latin), a name's marked vowels spelled as two letters (name_parts), and a short
# name's fleeting-vowel, yo-diminutive, Finnish pet and Celtic forms read wherever written titled (v10_forms). Matching
# only widens.
# v11 (owner ruling of 20 Nov 2026): the first NARROWING. A journal row (and an interest label or an inferred fact's
# value, which cite its rule) withholds on a whole protected name or alias only, never on one word of a longer name
# (`_hits`). On a copy of the owner's node one Off-limits entry whose name holds two everyday words withheld 61 of 710
# journal entries from routines for those words alone ("60-year-old", "a taco place"). Every other kind keeps v8.
VERSION = "node-observed-entity-boundary/v11"
# The context REVISION a share index seals for each member (`check`; search_index.py `entity_dependencies` and
# `entity_context_revision`) is content-based (BL-155, 1.5.2): it leaves out the columns the message store
# rewrites on every sync batch that touches a conversation (conversations_tables.py `_upsert_conversation_row`
# and the participants upsert set `updated_at = datetime('now')`), so a batch that adds nothing a share decides
# on no longer stales every index holding a message of that conversation. These columns record when a row was
# touched, never who is in it or what was said. The VETO (`matched`) still reads every column of every row on
# every check, so a protected name or id written anywhere, these columns included, withholds at once whatever
# the revision says. Every index sealed before this contract fails its dependency check once and rebuilds once.
CONTEXT_REVISION_CONTRACT = "context-bookkeeping-free/v1"
CONTEXT_BOOKKEEPING = {
    "conversations": frozenset({"created_at", "updated_at"}),
    "conversation_participants": frozenset({"created_at", "updated_at"}),
}
# Evidence leaves with no conversational context (evidence_families, IF-5).
CONTEXTLESS_TABLES = frozenset({"journal_entries"})
# The family whose rows first matched each part of a protected name (v3, module docstring). Since v8 every row and
# every derived text is read that way (observe, legacy_veto, mentions_protected); the constant stays for the families
# that cite the journal's rule by name (interest labels, inferred fact values).
NAME_PART_TABLES = frozenset({"journal_entries"})
# Columns that hold names only (v8): every word there is read as a name, whatever its case or place, so a form in lower
# case or opening the list withholds as it would as a proper noun. A journal entry's people column.
NAMES_ONLY_COLUMNS = frozenset({"people"})
# The column of an Off-limits entry that lists which of its aliases are a handle, a username or an id and not a name
# (`features.lifecycle.blackhole.IDENTIFIERS_COLUMN`; written by the step that carries the older per-person excludes).
# Optional: a database, or an entry, without it reads every alias as a name.
IDENTIFIER_ALIASES = "identifier_aliases_json"
# The column that says what of an entry the upgrade carried and the owner has not acted on
# (`features.lifecycle.blackhole.WAITING_COLUMN`). Every share reads such an entry like any other: the default below.
CARRIED_WAITING = "carried_waiting_json"
#: A value of the boundary's `waiting` argument: the boundary over only the entries that are carried and waiting.
ONLY_WAITING = "only"
# A part is a whole word of at least this many letters; an initial or a two-letter particle is never one.
# (The interest lane's label rule, IF-5 section 1.3, uses four; a journal entry is private writing and
# a three-letter given name is common enough that the whole-term scan already treats three as a word.)
MIN_NAME_PART_LETTERS = 3
# Words that are never a name nor a word of one, so never a name PART (`name_parts`, `short_name_words`): the article,
# and the connectives and demonstratives that join or lead the words of a longer name or a title ("the <name> App",
# "Friends of the Park and Garden"). A part withholds where it is written capitalised, and a three-letter one through
# its pet-name forms in any case, so one alias the resolver learned from one chat message, "the <name> App" on a
# product that shares a protected whole name, withheld every sentence that opens with "The" and every sentence with
# "they" or "them" in it (forms of "the"): every answer on the node. A whole term is untouched (an alias that IS one of these words stays a protected term), and so is every other
# word of the name. Deliberately not `_FUNCTION_WORDS`, the genitive rule's list: it holds given names ("Will", "May",
# "Can") that must stay parts. Proposed disclosure rule, pending the owner's ruling (DISCLOSURE_RULES.md).
NEVER_NAME_PARTS = frozenset({"the", "and", "for", "from", "with", "into", "onto", "this", "that", "these", "those"})
WORDS = re.compile(r"[^\W_]+")  # the same word pattern the interest lane's `_WORDS` uses
UNAVAILABLE = "entity_protection_lineage_unavailable"
MAX_ROWS = 100_000
MAX_CONTEXT_ROWS = 10_000
MAX_SURFACE_BYTES = 2_097_152
MAX_DEPTH = 32
# The item rule's id lookup (`carries_a_reached_id`): an id is at most this long, and one id names at most this many
# rows of one table (a conversation id can recur across datasets; more than this is a fault, not a list to walk).
MAX_ID_CHARS = 256
MAX_ID_ROWS = 16
# A deliberately pinned small set, not a claim of Unicode confusable coverage.
CONFUSABLES = str.maketrans({"а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "м": "m",
    "у": "y", "і": "i", "ј": "j", "Α": "a", "Β": "b", "Ε": "e", "Η": "h", "Ι": "i",
    "Κ": "k", "Μ": "m", "Ν": "n", "Ο": "o", "Ρ": "p", "Τ": "t", "Χ": "x",
    "α": "a", "β": "b", "ε": "e", "η": "h", "ι": "i", "κ": "k", "μ": "m", "ν": "n",
    "ο": "o", "ρ": "p", "τ": "t", "χ": "x"})


# Default-ignorable code points (Unicode's Default_Ignorable_Code_Point), read through like the format and mark
# characters `normalized` drops (v6): among them the fillers Python counts as letters (U+115F, U+1160, U+3164,
# U+FFA0), the reserved ignorables and the whole tag block. A tag character is an invisible copy of a printable ASCII
# character, so a name can be spelled in tags alone: text_hits withholds any text that carries one.
_IGNORABLE = dict.fromkeys([0x00AD, 0x034F, 0x061C, 0x115F, 0x1160, 0x17B4, 0x17B5, *range(0x180B, 0x1810),
                            *range(0x200B, 0x2010), *range(0x202A, 0x202F), *range(0x2060, 0x2070), 0x3164,
                            *range(0xFE00, 0xFE10), 0xFEFF, 0xFFA0, *range(0xFFF0, 0xFFF9), *range(0x1BCA0, 0x1BCA4),
                            *range(0x1D173, 0x1D17B), *range(0xE0000, 0xE1000)])
TAG_CHARACTERS = re.compile("[" + chr(0xE0000) + "-" + chr(0xE007F) + "]")


class _Normalizer:
    """NR166B cache 3: `normalized` and `skeleton` remembered per string for the length of one `one_pass` scope, on
    the thread that opened it, and nowhere else.

    Unlike the boundary's other memory this holds text: the strings the matcher normalises (a message's readings, its
    tokens, the names it compares them with) and what they normalise to. That is why it lives only in the scope's
    context variable (`_PASS_NORMALIZER`), is never module state and never a process-wide cache, is emptied when the
    scope ends on every path, and stops taking new strings past LIMIT characters (it then computes, as without it).
    A context the scope's own context was copied into (an asyncio task started inside it) sees it closed and empty
    once the scope ends; another thread never reads it.

    NR175: `loose` remembers here too (`loose`), for the same reason: it is given the words of the texts it reads.

    `keep_max` (a share-index build's scope, `build_normalizer`): strings longer than it are computed and not kept."""

    __slots__ = ("thread", "open", "normalized", "skeleton", "loose", "chars", "keep_max")
    #: Characters kept (keys and values together) before it stops taking more: about 8 MB of str on a node.
    LIMIT = 4_000_000

    def __init__(self, keep_max: int | None = None):
        self.thread = threading.get_ident()
        self.open = True
        self.normalized, self.skeleton, self.loose, self.chars = {}, {}, {}, 0
        self.keep_max = keep_max

    def usable(self) -> bool:
        return self.open and self.thread == threading.get_ident()

    def keep(self, table: dict, value: str, found: str) -> None:
        if self.keep_max is not None and len(value) > self.keep_max:
            return
        size = len(value) + len(found)
        if self.chars + size <= self.LIMIT:
            table[value] = found
            self.chars += size

    def close(self) -> None:
        self.open = False
        self.normalized.clear()
        self.skeleton.clear()
        self.loose.clear()
        self.chars = 0


#: The scope's normaliser memory (`_Normalizer`), set by `EntityBoundary.one_pass` and reset on its way out; None
#: everywhere else. A context variable, so a thread that never entered a scope never sees one.
_PASS_NORMALIZER: contextvars.ContextVar = contextvars.ContextVar("entity_boundary_pass_normalizer", default=None)

#: A share-index build's normaliser keeps only strings up to this many characters (`build_normalizer`).
BUILD_KEEP_MAX = 64


@contextlib.contextmanager
def build_normalizer():
    """Cache 3 alone (`_Normalizer`), for one share-index build: search_index `_rebuild_now`, around its attempts.

    The build opens no boundary pass (`one_pass`: `_rebuild_once` is pinned by the grant census), so until this every
    row it matched normalised every token of every reading again. Measured on a copy of the owner's node (4 Nov 2026,
    one 478-member share): 33 M `_normalized` calls, about 40% of the build's CPU. The memory is the one `one_pass`
    sets, with the same bounds and the same end on every path; it only holds no string longer than `BUILD_KEEP_MAX`.
    A whole message rarely repeats inside a build and filled the 4 M-character budget with 31.5 k of them, after which
    nothing more was kept and the build took as long as without it (200 s); the short strings (tokens, names) are what
    repeat: 200 s -> 130 s, its gated publish 20.5 s -> 14.5 s, the published members, terms and vectors identical.
    `normalized` and `skeleton` are pure functions of the string, so what is kept is what would be computed. A scope
    already open on this thread is used as it is. With PASS_MEMORY off nothing is kept, as for `one_pass`."""
    current = _PASS_NORMALIZER.get()
    if not PASS_MEMORY or (current is not None and current.usable()):
        yield
        return
    normalizer = _Normalizer(keep_max=BUILD_KEEP_MAX)
    token = _PASS_NORMALIZER.set(normalizer)
    try:
        yield
    finally:
        normalizer.close()
        try:
            _PASS_NORMALIZER.reset(token)
        except ValueError:   # left in another context than it was entered in: none is left set here
            _PASS_NORMALIZER.set(None)

#: NR175: whether a boundary remembers the forms of its term sets (`_per_boundary`). Only the equivalence proof and the
#: tests turn it off, to compare the memory with none; it is not a switch of the node's.
FORMS_MEMORY = True
#: NR175: the forms memory (a dict) of the boundary whose `_hits` or `_in_a_run` is running on this context, set and
#: reset by `EntityBoundary._forms_scope`; None everywhere else.
_BOUNDARY_FORMS: contextvars.ContextVar = contextvars.ContextVar("entity_boundary_forms", default=None)
#: NR175: the mark `forms_memory` leaves in its dict when the block ends. A context copied inside the block (a task it
#: started) still sees the dict after the block; it finds it emptied and marked, and computes in full from then on.
_ENDED = object()


def _per_boundary(function):
    """NR175: `function`'s answer remembered per key in the memory of the boundary whose match is running
    (`_BOUNDARY_FORMS`), and computed in full anywhere else (a `text_hits` caller with no boundary).

    For the functions of a whole term set (`_variants` ... `_v10_long`, `unspaced_terms`), until NR175 module-level
    `functools.lru_cache`s: their keys are the Off-limits vocabulary (the names and identifiers the owner protects),
    and a process-wide cache kept them, and every form made of them, until the node stopped (owner rule: nothing
    derived from the owner's text outlives the request it was read for). Now the memory is a dict on the
    `EntityBoundary` (`_forms`), which holds the same vocabulary in `terms` and is dropped with it; a boundary is built
    for one request, read, search, build, guard call or write transaction, or (NR186, switched off by default) kept
    for one automatic-review pass, which empties this memory and marks it ended when the pass ends
    (`review_pass_boundary`). A boundary only ever asks for its own term sets, so the memory holds a few entries.

    The same answer: each such function reads only its argument and fixed module tables, so its answer is a function
    of the key, as the lru_cache already assumed; a raise is never kept. Each function's table is keyed by the
    function itself, so two functions never share one."""

    @functools.wraps(function)
    def remembered(key):
        memory = _BOUNDARY_FORMS.get()
        if memory is None or not FORMS_MEMORY or _ENDED in memory:
            return function(key)
        table = memory.setdefault(function, {})
        try:
            return table[key]
        except KeyError:
            found = table[key] = function(key)
            return found
    return remembered


@contextlib.contextmanager
def forms_memory():
    """NR175: for a caller that matches with `text_hits` directly, several texts against one term set (the message
    review's floors, which read the boundary's own terms): the forms of a term set remembered for the length of the
    `with` block in a fresh dict, as `_per_boundary` does for a boundary's match; nothing outlives the block. Inside a
    boundary's match, or an outer block, that memory is used and nothing new is made.

    On the way out the variable is reset and the dict emptied and marked ended (`_ENDED`): a task started inside the
    block keeps a copy of the context, and so of the dict, after the block; it computes in full and keeps nothing.
    (A boundary's own memory, `_forms_scope`, is the boundary's and is not emptied there.)"""
    if _BOUNDARY_FORMS.get() is not None:
        yield
        return
    memory = {}
    token = _BOUNDARY_FORMS.set(memory)
    try:
        yield
    finally:
        _BOUNDARY_FORMS.reset(token)
        memory.clear()
        memory[_ENDED] = True


def _normalized(value: str) -> str:
    value = html.unescape(value).translate(_IGNORABLE).translate(CONFUSABLES)
    value = unicodedata.normalize("NFKD", value).casefold().translate(CONFUSABLES)
    return "".join(str(unicodedata.decimal(ch)) if ch.isdecimal() else ch
                   for ch in value if unicodedata.category(ch) not in {"Mn", "Mc", "Me", "Cf"})


def normalized(value: str) -> str:
    """The text as the matcher compares it (`_normalized`). A pure function of the string: inside a `one_pass` scope
    its answer for an exact `str` is remembered for the scope (`_Normalizer`)."""
    memory = _PASS_NORMALIZER.get()
    if memory is None or type(value) is not str or not memory.usable():
        return _normalized(value)
    found = memory.normalized.get(value)
    if found is None:
        found = _normalized(value)
        memory.keep(memory.normalized, value, found)
    return found


def skeleton(value: str) -> str:
    memory = _PASS_NORMALIZER.get()
    if memory is None or type(value) is not str or not memory.usable():
        return "".join(ch for ch in normalized(value) if ch.isalnum())
    found = memory.skeleton.get(value)
    if found is None:
        found = "".join(ch for ch in normalized(value) if ch.isalnum())
        memory.keep(memory.skeleton, value, found)
    return found


def name_parts(value: str) -> set:
    """The parts of one name: each whitespace/punctuation-separated word with at least
    MIN_NAME_PART_LETTERS letters, as the skeleton `_hits` gives a row's own words. BL-126: a word written wholly in
    a script with no space between words (UNSPACED) is a part from UNSPACED_TERM_CHARS letters, as a short name in
    such a script is a term ("田中" of "田中 太郎"); `_reading_hits` finds such a part anywhere in a run of the text.
    v10 (BL-172): a name with a letter that is also written as two letters without its mark (DIGRAPH_SPELLINGS: Å as
    "Aa", Ä and Æ as "Ae", Ö and Ø as "Oe", Ü as "Ue") also has the parts of that spelling ("Aase" of "Åse"): the
    normalisation drops the mark and reads "Åse" as "ase", which "Aase" never equals."""
    parts = set()
    spellings = [value]
    composed = unicodedata.normalize("NFC", value)
    if not _DIGRAPH_LETTERS.isdisjoint(composed):
        spellings.append(composed.translate(DIGRAPH_SPELLINGS))
    for spelling in spellings:
        for word in WORDS.findall(normalized(spelling)):
            part = skeleton(word)
            if part in NEVER_NAME_PARTS:
                continue
            letters = sum(ch.isalpha() for ch in part)
            if letters >= MIN_NAME_PART_LETTERS or (letters >= UNSPACED_TERM_CHARS
                                                     and all(UNSPACED.match(ch) for ch in part)):
                parts.add(part)
    return parts


#: v10 (BL-172): how Scandinavian and German write a marked vowel without its mark ("Aase" for "Åse", "Mueller" for
#: "Müller"). Name side only: a text writing "aa" or "ue" is never read as the marked letter.
DIGRAPH_SPELLINGS = str.maketrans({"å": "aa", "Å": "Aa", "ä": "ae", "Ä": "Ae", "æ": "ae", "Æ": "Ae", "ö": "oe",
                                   "Ö": "Oe", "ø": "oe", "Ø": "Oe", "ü": "ue", "Ü": "Ue"})
_DIGRAPH_LETTERS = frozenset("åÅäÄæÆöÖøØüÜ")


def short_name_words(value: str) -> set:
    """The words of one name that also withhold through their pet-name forms (short_variants) in NAME_PART_TABLES:
    two or three ASCII letters. A three-letter word is a name part as well, so it also matches bare; a two-letter
    word matches only through its forms ("Jo" as Joey or Josie), never bare or repeated (name_word_variants), so a
    particle stays a particle ("de", "la"). A two-letter word with no vowel is a title or a pair of initials ("Dr",
    "St", "Jr") and takes no forms: "Dr" would make "dry" one."""
    words = set()
    for word in WORDS.findall(normalized(value)):
        part = skeleton(word)
        if part in NEVER_NAME_PARTS:
            continue
        if (2 <= len(part) < SHORT_TERM_CHARS and part.isascii() and part.isalpha()
                and (len(part) == 3 or not _VOWELS.isdisjoint(part))):
            words.add(part)
    return words


#: The kinds of entity whose names withhold word by word (the owner's ruling of 9 Dec 2026, DR-82: "only people's names
#: word by word"). A person's first name or surname alone names them. Every other kind (an organisation, a product, a
#: work, a place, a goal, a topic) withholds on a whole name or alias only, and a name of one word is whole, so it keeps
#: its part and every form. An entity whose kind is unknown (a row or a node without `entity_type`, an Off-limits
#: entry with no entity, a merge tombstone) is read as a person: the reading that withholds more.
PERSON_TYPES = frozenset({"person"})


def word_by_word(entity_type) -> bool:
    """Whether the names of an entity of this kind give name parts and short words for every name (a person, or a
    kind not known), or only for a name of one word (every other kind)."""
    if not isinstance(entity_type, str) or not entity_type.strip():
        return True
    return entity_type.strip().casefold() in PERSON_TYPES


def worded(values, entity_type) -> list:
    """The names among `values` that give name parts and short words for an entity of this kind (`word_by_word`)."""
    values = list(values)
    return values if word_by_word(entity_type) else [value for value in values if value and one_word_name(value)]


def one_word_name(value: str) -> bool:
    """Whether a name is ONE word (v11): its parts are then the whole name, not a word of a longer one. A journal row
    reads only these parts and short words, so a one-word name or alias keeps every form ("Torpon" of "Torppo",
    "Таечка" of "Тая") while one word of a longer name is no match there."""
    return len(WORDS.findall(normalized(value))) == 1


# A term shorter than this matches whole tokens only: initials and short names must not match every occurrence
# inside a larger word ("M.E." in "message"). A longer one matches anywhere in the separator-free text.
SHORT_TERM_CHARS = 4
# Scripts written with no space between words: Han, kana, Thai, Lao and Khmer (the list the Off-limits clean-up
# reads, `features.lifecycle.blackhole_rebuild.UNSPACED`; a test holds the two equal). A name in one of these stands
# inside a run of other letters of the same script, so it is never a whole token of running text: "whole tokens only"
# released every sentence that named a person by a two- or three-character name ("王伟", "田中", "たなか"), and a
# handle or username in such a script of any length since identifiers match only as themselves (the fourth round).
# A term written wholly in these scripts is therefore found anywhere in the text, from UNSPACED_TERM_CHARS
# characters: two are a whole name there. A tightening only: every other match is made exactly as before.
UNSPACED = re.compile(
    "[\u0e00-\u0e7f\u0e80-\u0eff\u1780-\u17ff\u19e0-\u19ff\u3005-\u3007\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf"
    "\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f\U00020000-\U0002fa1f]")
UNSPACED_TERM_CHARS = 2
_VOWELS = frozenset("aeiouy")
# English never doubles these before a pet-name ending.
_UNDOUBLED = frozenset("hjqwxy")
# Apostrophe-like LETTERS (Unicode Lm, and the saltillo): `[^\W_]+` keeps them inside a word, so "Abe\u02bcs" does
# not split into "Abe" and "s" the way "Abe's" and "Abe\u2019s" do.
APOSTROPHE_LETTERS = "\u02b9\u02ba\u02bb\u02bc\u02bd\u02be\u02bf\u02c8\u02ee\ua78c"
_SEPARATORS = re.compile(r"[\s@:/<>]+")
_WORD_WITHOUT_APOSTROPHE = re.compile(f"[^\\W_{APOSTROPHE_LETTERS}]+")
_STRETCHED = re.compile(r"([^\W\d_])\1{2,}")
# A pet-name form written with its last letter doubled ("Abeyy", "Sammyy") reads as the form. Only forms: a doubled
# final vowel is ordinary spelling ("too", "boo", "see"), so reading it once would turn short names into words.
_DOUBLED_ENDINGS = frozenset("aeioy")


def short_variants(term: str) -> frozenset:
    """The pet-name and inflected forms of one short protected term that also withhold, as whole tokens.

    A protected "Abe" written "Abey", or a "Sam" written "Sammy", is one token that is not the term, so whole-token
    matching alone released it. English builds these forms by adding an ending, so for a term of two or three ASCII
    letters (a skeleton: case-folded, marks and format characters removed) this adds:
      - after a consonant (Sam, Pat, Ben): y, ie, ey, i, s, sy, sie, bo, ji (Katie, Sami, Sams, Patsy, Jimbo,
        Benji). After a vowel and one consonant the consonant also doubles before y, ie, ey, i, o, a (Sammy,
        Eddie, Robbo, Gazza), except h, j, q, w, x and y, which English does not double; a c doubles as ck too
        (Vicky, Becky). A two-letter term takes the doubled forms only (Ally, Eddie, Emma): "An" would make
        "any", "It" "its";
      - after the e of a three-letter term (Abe, Joe, Zoe): y (Abey, Joey); a vowel, a consonant and e (Abe, Eve,
        Ike) also drops the e before ie, i (Abie, Evie, Abi);
      - after any other vowel or y (Jo, Lou, Ty): ey, ie, sie (Joey, Louie, Josie), and a two-letter term doubles
        (Jojo);
      - and each form above with a plural or possessive s (Sammys, Joeys). A bare s follows only a three-letter
        term's last consonant (Sams): after a vowel it makes "has", "was", "yes", "days" and "does".
    Endings that turn common short names into ordinary words are left out: "-so" (also), "-e" (same), "-it"
    (edit), "-in" (join), "-es" (times, sales), "-y" after a, i, o or u (joy, boy, day), and an undoubled -o or
    -a (halo, solo, memo, beta, mega, data). A one-letter term (an initial), a two-letter term with no vowel
    (initials or a title: "T.H." would make "this" and "they", "Dr" "dry") and a term with a digit or another
    script get no forms.
    """
    if not (2 <= len(term) < SHORT_TERM_CHARS and term.isascii() and term.isalpha()):
        return frozenset()
    if len(term) == 2 and _VOWELS.isdisjoint(term):
        return frozenset()
    last = term[-1]
    if last not in _VOWELS:
        forms = set() if len(term) == 2 else {term + ending for ending in ("y", "ie", "ey", "i", "s", "sy", "sie",
                                                                          "bo", "ji")}
        if term[-2] in _VOWELS and last not in _UNDOUBLED:
            for double in (("c", "k") if last == "c" else (last,)):
                forms.update(term + double + ending for ending in ("y", "ie", "ey", "i", "o", "a"))
    elif last == "e" and len(term) == 3:
        forms = {term + "y"}
        # Not after two consonants ("Tre" would give "try"), and never e-drop + y ("Ane" would give "any").
        if term[0] in _VOWELS and term[1] not in _VOWELS:
            forms.update(term[:2] + ending for ending in ("ie", "i"))
    else:
        forms = {term + ending for ending in ("ey", "ie", "sie")}
        if len(term) == 2:
            forms.add(term + term)
    forms.update([form + "s" for form in forms if not form.endswith("s")])
    return frozenset(forms - {term})


@_per_boundary
def _variants(short_terms: frozenset) -> frozenset:
    return frozenset().union(*map(short_variants, short_terms))


def name_word_variants(word: str) -> frozenset:
    """short_variants of one journal name word (short_name_words), without a two-letter word's repeat: the bare word
    is never matched (a particle, or a short word such as "Ma" or "Ha"), and its repeat is as ordinary ("mama",
    "haha"). A registered alias keeps its repeat (Jojo)."""
    forms = short_variants(word)
    return forms - {word + word, word + word + "s"} if len(word) == 2 else forms


@_per_boundary
def _word_variants(words: frozenset) -> frozenset:
    return frozenset().union(*map(name_word_variants, words))


# Inflected forms of a short name (v5). English adds a pet-name ending (short_variants); a Slavic language declines the
# name itself ("u Uli", "z Ulą", "do Janka", "s Ivem"), and a possessive can lose its apostrophe ("Iras car"). These
# endings also make ordinary words ("Ana" would make "any", "Doe" "does", "Wa" "was", "Dan" "Dana"), so a form withholds
# only where the text writes it as a proper noun (proper_tokens): capitalised and, in prose, neither the first word of a
# sentence, line or list item nor a word in capitals, which is more often an acronym ("PII" would be Pia's, "IDE"
# Ida's). Measured on the engine's own English (50,584 lines), these forms would newly withhold, in any case, 109 lines
# for 69 typical short aliases, 543 for 15 short Slavic names and 4,080 for 7 that are common-word stems; capitalised
# anywhere, 66, 72 and 97; as proper nouns, 50, 11 and 15. Finnish and Hungarian case endings, Germanic diminutives and
# the rarer Romance ones (-ico, -illa, -inho, -ette) are left out: on a two- or three-letter name they make English
# words and names that merely start with it (Pasta, Malta, Robert, Melissa, Kitchen, Vanilla).
#
# Case endings. A three-letter name ending in a vowel after a consonant declines on its stem (Ula: ul-), whether it
# ends in a (Uli, Ulu, Ulej, Olyu), o (Iva, Ivovi, Ivem), e or i; one ending in a after another vowel too (Mia: Mii).
_VOWEL_STEM_CASE = ("i", "y", "e", "ie", "o", "u", "ou", "oj", "oy", "ej", "om", "ach", "ami",   # Ula: Uli, Ulu, Ulej
                    "yu", "ju", "oyu", "oju", "eyu")                                             # Ola: Olyu, Oloyu
_O_STEM_CASE = ("a", "owi", "ovi", "em")                                                         # Ivo: Iva, Ivovi, Ivem
_VOWEL_PAIR_CASE = ("i", "u", "ou", "yu", "ju", "ey", "ej", "ei")        # Mia: Mii, Miu, Miej (no -e: Lea would be Lee)
_ADJECTIVAL = ("go", "mu", "m", "ego", "emu")                                    # Joe: Joego, Joem; Ali: Aliego, Alim
_CONSONANT_CASE = ("a", "u", "owi", "ovi", "em", "iem", "om", "ach", "ami", "ou", "ovu", "ova", "ove", "ovy")  # Zan: Zana
# Diminutive suffixes, each with the case endings it takes: Polish, Czech, Slovak and Russian (Ulka, Ulki, Ulce, Ulinka,
# Ulicka, Ulechka, Ulya; Zanek, Zanka, Zankiem, Zankom, Zanko, Zanik, Zanicek, Zanushka; Reosia, Reosiem), and Spanish
# and Italian -ita, -ito, -ina, -ino, -etta and -etto (Anita, Zanito).
_VOWEL_STEM_DIMINUTIVES = (
    *("k" + e for e in ("a", "i", "e", "o", "u", "oy", "oj")), "ce",
    *(d + e for d in ("enk", "echk", "ochk", "ushk", "ink", "ick", "eck", "usk", "unk")
      for e in ("a", "i", "e", "o", "u", "y", "ou", "oy", "oj")), "ence",
    *(d + e for d in ("uni", "usi", "ci", "si", "ni", "y") for e in ("", "a", "e", "u", "o")),
    "ita", "ito", "ina", "ino", "etta")
_CONSONANT_DIMINUTIVES = (
    "ek", *("k" + e for e in ("a", "u", "i", "o", "em", "om", "iem", "owi", "ovi")),
    *(d + e for d in ("i", "usi", "uni") for e in ("o", "a", "u", "em", "owi")), "us",
    "ik", *(d + e for d in ("ik", "ick", "ink", "ousk", "ushk", "echk")
            for e in ("a", "u", "y", "i", "e", "ou", "em", "ovi", "owi")), "icek", "inek", "ousek",
    "ito", "ita", "ino", "ina", "etto", "etta")
_NAME_DIMINUTIVES = ("s", *("si" + e for e in ("", "a", "u", "o", "e", "em", "owi")))                  # Reo: Reosia
_PALATAL = {"d": "dz", "t": "c", "g": "dz", "k": "c", "r": "rz"}                                         # Ada: Adzie
# The first word of a sentence, a line or a list item is capitalised whatever it is. Only the last _OPENING_WINDOW
# characters before a word are read, so a long text costs one pass; a longer run of spaces or bullets reads as not
# opening (the form withholds).
_SENTENCE_START = re.compile(r"(?:(?:\A|\n)[\s\-*\u2022\u00b7>#\d.)]*|[.!?]['\"\u2019\u201d)\]]*\s)\s*['\"\u2018\u201c(\[]*\Z")
_OPENING_WINDOW = 64


def inflected_forms(term: str) -> frozenset:
    """The inflected forms of one short protected term (two or three ASCII letters with a vowel) that withhold where
    written as a proper noun (text_hits):
      - the name with a possessive or diminutive s, and that diminutive's case forms (Reos, Reosia, Reosiem; Iras,
        Bos);
      - a three-letter name ending in a vowel after a consonant declines on its stem: case endings (Uli, Uly, Ulu,
        Ulie, Uloj, Olyu, Oloyu; Iva, Ivovi, Ivem), a palatalised stem (Ada: Adzie; Ota: Ocie) and diminutives in their
        case forms (Ulka, Ulki, Ulce, Ulunia, Ulusiu, Ulenki, Ulechka, Ulinka, Ulicka, Ulya, Ulita); one ending in e or
        i also declines as an adjective (Joego, Joem; Aliego, Alego, Alim), and one ending in a after another vowel
        on its stem (Mii, Miu, Miej);
      - a name ending in a consonant, or in y after a vowel, takes case endings (Zana, Zanu, Zanowi, Zanem; Raya,
        Rayem), a palatalised locative (Ved: Vedzie) and diminutives in their case forms (Zanek, Zanka, Zankiem,
        Zankom, Zanko, Zanio, Zaniem, Zanusia, Zanik, Zanicka, Zanushka, Zanito).
    No "-e" after a consonant (Czech and Russian only, and it makes "same", "time" and "done").
    """
    if not (2 <= len(term) < SHORT_TERM_CHARS and term.isascii() and term.isalpha()) or _VOWELS.isdisjoint(term):
        return frozenset()
    made = [(term, _NAME_DIMINUTIVES)]
    if term[-1] not in _VOWELS or (term[-1] == "y" and term[-2] in _VOWELS):                    # Zan; Ray, Roy
        made.append((term, _CONSONANT_CASE + _CONSONANT_DIMINUTIVES))
        if term[-1] in _PALATAL and term[-2] in _VOWELS:
            made.append((term[:-1] + _PALATAL[term[-1]], ("ie", "e")))
    elif len(term) == 3 and term[1] not in _VOWELS:                                             # Ula, Ivo, Abe, Ali
        stem = term[:2]
        made.append((stem, _VOWEL_STEM_CASE + _VOWEL_STEM_DIMINUTIVES + (_O_STEM_CASE if term[-1] == "o" else ())
                     + (("ego", "emu") if term[-1] == "i" else ())))
        if term[-1] in "ei":
            made.append((term, _ADJECTIVAL))
        if stem[-1] in _PALATAL:
            made.append((stem[:-1] + _PALATAL[stem[-1]], ("ie", "e")))
    elif len(term) == 3 and term[-1] == "a":                                                    # Mia, Lea
        made.append((term[:2], _VOWEL_PAIR_CASE))
    elif len(term) == 3 and term[-1] in "ei":                                                   # Joe, Lee
        made.append((term, _ADJECTIVAL))
    return frozenset({base + ending for base, endings in made for ending in endings} - {term})


@_per_boundary
def _inflections(short_terms: frozenset) -> frozenset:
    return frozenset().union(*map(inflected_forms, short_terms))


# v6: a short name that is not itself an English word (english_short_words: "ray", "day" and "eve" are) is a name
# wherever it is written, so its forms also withhold where written capitalised but not as a proper noun: a
# sentence's first word ("Ilos car is red"), a word in capitals. A form that is itself a short English word ("Was",
# "Days") does not, and an English word's forms keep v5's place ("Rays of light" opens a sentence). Such a name also
# takes the endings a multilingual owner writes on a name and a doubled first syllable (Mimi for Mia).
_FOREIGN_ENDINGS = (
    "lle", "lla", "lta", "ssa", "sta", "ksi",       # Finnish: Ilolle, Ilossa
    "tje", "je", "pje", "etje",                      # Dutch: Ilotje
    "ren", "rekin", "ri", "ra", "ko", "rentzat",     # Basque: Iloren, Ilorekin
    "ele", "le", "ke", "nyu",                        # Yiddish: Ilole, Iloke
    "ya", "ssi", "nim", "ah", "iya",                 # Korean: Iloya, Ilossi
    # v7 (Lane P4): Hungarian (Ilonak, Ilohoz), Turkish without its apostrophe (Ilonun, Ilodan, Ilolar), Lithuanian
    # (Iloje), Greek written in Latin (Ilaki), Romanian (Ilului), Estonian (Ilosse); on a stem too (Ula: Ulanak)
    "nak", "nek", "val", "vel", "hoz", "hez", "nal", "nel", "tol", "rol", "bol", "ban", "ben", "ert", "kor", "kent",
    "nin", "nun", "den", "dan", "ten", "tan", "yle", "yla", "ler", "lar", "cik", "cuk", "cim", "oje", "eje", "aki",
    "akis", "oula", "itsa", "ului", "uta", "sse")
# v7: the one- and two-letter case endings of those languages (Hungarian -t, -ba, -re; Turkish -e, -a, -in, -de;
# Lithuanian and Latvian -as, -ui, -os; Greek -ou, -i; Romanian -ul; Icelandic -ar, -ur; Estonian -ga, -st) make
# English words that open sentences ("Time", "Most", "More", "URL"), so on a name that is not an English word they
# withhold only where written as a proper noun, like v5's forms, and never as a short English word
# (short_named_forms). Not a single consonant (Finnish -n, Hungarian -t, Estonian -l, -d): on a name it makes other
# names and places that are proper nouns too ("Iran" for Ira, "Abel" for Abe).
_SHORT_FOREIGN_ENDINGS = (
    "ot", "et", "at", "ba", "be", "re", "ig", "in", "un", "e", "a", "ye", "de", "da", "te", "ta", "la", "i", "yi",
    "u", "yu", "as", "is", "ys", "us", "o", "ui", "ai", "os", "ei", "am", "ou", "ul", "ii", "ar", "ur", "nu", "ni",
    "na", "ga", "lt", "st", "ks")


def named_forms(term: str) -> frozenset:
    """The forms of a short protected term that is not itself an English word which withhold wherever written
    capitalised (text_hits): its inflected_forms, the _FOREIGN_ENDINGS on the name (and on its stem, for a
    three-letter name ending in a vowel after a consonant), and the name or its first two letters doubled; never a
    short English word (english_short_words)."""
    if (term in WORDS_2_3 or not (2 <= len(term) < SHORT_TERM_CHARS and term.isascii() and term.isalpha())
            or _VOWELS.isdisjoint(term)):
        return frozenset()
    bases = [term] + ([term[:2]] if len(term) == 3 and term[-1] in _VOWELS and term[1] not in _VOWELS else [])
    forms = set(inflected_forms(term)) | {base + ending for base in bases for ending in _FOREIGN_ENDINGS}
    forms.update((term * 2, term[:2] * 2))
    if term[-1] not in _VOWELS:                                       # Hungarian -val/-vel after a consonant: Zannal
        forms.update(term + term[-1] + ending for ending in ("al", "el"))
    return frozenset(forms - {term} - WORDS_2_3 - WORDS_ENDING_S_3_4)


@_per_boundary
def _named(short_terms: frozenset) -> frozenset:
    return frozenset().union(*map(named_forms, short_terms))


def short_named_forms(term: str) -> frozenset:
    """The _SHORT_FOREIGN_ENDINGS on a short protected term that is not an English word (and on its stem, as
    named_forms), less its named_forms and any short English word: these withhold only where written as a proper
    noun (text_hits)."""
    if not named_forms(term):
        return frozenset()
    bases = [term] + ([term[:2]] if len(term) == 3 and term[-1] in _VOWELS and term[1] not in _VOWELS else [])
    forms = {base + ending for base in bases for ending in _SHORT_FOREIGN_ENDINGS}
    return frozenset(forms - named_forms(term) - {term} - _ENGLISH_UP_TO_4)


# Every short English word a one- or two-letter ending could make: two to four letters, and the plurals of the two-
# and three-letter ones ("ids", "ads", "days").
_ENGLISH_UP_TO_4 = WORDS_2_3 | WORDS_ENDING_S_3_4 | WORDS_4 | frozenset(word + "s" for word in WORDS_2_3)


@_per_boundary
def _short_named(short_terms: frozenset) -> frozenset:
    return frozenset().union(*map(short_named_forms, short_terms))


def _capital_tokens(text: str) -> tuple:
    """(proper, capitalised, lower): the tokens of the words one text writes as a proper noun (proper_tokens), of every
    word it writes with a capital first letter, and (v8) of every word it writes in lower case."""
    raw = unicodedata.normalize("NFKD", html.unescape(text).translate(_IGNORABLE))
    raw = "".join(ch for ch in raw if unicodedata.category(ch) not in {"Mn", "Mc", "Me", "Cf"})
    words = list(WORDS.finditer(raw))
    prose = any(match.group(0)[0].islower() for match in words)
    proper, capitalised, lower = set(), set(), set()
    for match in words:
        word = match.group(0)
        if word[0].isupper():
            tokens = tokens_of(normalized(word))
            capitalised.update(tokens)
            if not (prose and (len(word) > 1 and word.isupper() or _SENTENCE_START.search(
                    raw, max(0, match.start() - _OPENING_WINDOW), match.start()))):
                proper.update(tokens)
        elif word.islower():
            lower.update(tokens_of(normalized(word)))
    return proper, capitalised, lower


def proper_tokens(text: str) -> set:
    """The tokens of the words one text writes as a proper noun: a capital first letter (before case folding and
    confusable mapping, after invisible and combining characters are removed), not the first word of a sentence, a
    line or a list item, where every word is capitalised, and not a word written in capitals (an acronym). A text with
    no word in lower case is not prose (a people column, a name list, a field value): there every capitalised word
    counts."""
    return _capital_tokens(text)[0]


# v7 (Lane P4): the boundary also reads a text three more ways, each only adding matches (_readings): transliterated
# from Cyrillic and Greek, with stroked letters spelled out (a name written in another script: an independent blind
# set wrote Slavic and Greek case forms that way), with look-alike letters folded beyond CONFUSABLES (a Cyrillic or
# Greek letter that looks Latin), and with digits and symbols inside a word read as the letters they stand for (0 o,
# 1 i or l, 3 e, 4 a, 5 s, 7 t, 8 b, 9 g, @ a, $ s, ! i, | i or l), only in a word that also has a letter, so a plain
# number reads as written.
_TRANSLITERATION = {
    0x00C6: 'Ae', 0x00D0: 'D', 0x00D8: 'O', 0x00DE: 'Th', 0x00E6: 'ae', 0x00F0: 'd', 0x00F8: 'o', 0x00FE: 'th',
    0x0110: 'D', 0x0111: 'd', 0x0126: 'H', 0x0127: 'h', 0x0131: 'i', 0x0141: 'L', 0x0142: 'l', 0x0152: 'Oe',
    0x0153: 'oe', 0x0166: 'T', 0x0167: 't', 0x0180: 'b', 0x019A: 'l', 0x0268: 'i', 0x0289: 'u', 0x0391: 'A',
    0x0392: 'V', 0x0393: 'G', 0x0394: 'D', 0x0395: 'E', 0x0396: 'Z', 0x0397: 'I', 0x0398: 'Th', 0x0399: 'I',
    0x039A: 'K', 0x039B: 'L', 0x039C: 'M', 0x039D: 'N', 0x039E: 'X', 0x039F: 'O', 0x03A0: 'P', 0x03A1: 'R',
    0x03A3: 'S', 0x03A4: 'T', 0x03A5: 'Y', 0x03A6: 'F', 0x03A7: 'Ch', 0x03A8: 'Ps', 0x03A9: 'O', 0x03B1: 'a',
    0x03B2: 'v', 0x03B3: 'g', 0x03B4: 'd', 0x03B5: 'e', 0x03B6: 'z', 0x03B7: 'i', 0x03B8: 'th', 0x03B9: 'i',
    0x03BA: 'k', 0x03BB: 'l', 0x03BC: 'm', 0x03BD: 'n', 0x03BE: 'x', 0x03BF: 'o', 0x03C0: 'p', 0x03C1: 'r',
    0x03C2: 's', 0x03C3: 's', 0x03C4: 't', 0x03C5: 'y', 0x03C6: 'f', 0x03C7: 'ch', 0x03C8: 'ps', 0x03C9: 'o',
    0x0401: 'E', 0x0402: 'Dj', 0x0404: 'Ye', 0x0406: 'I', 0x0407: 'Yi', 0x0408: 'J', 0x0409: 'Lj', 0x040A: 'Nj',
    0x040B: 'C', 0x040E: 'U', 0x040F: 'Dz', 0x0410: 'A', 0x0411: 'B', 0x0412: 'V', 0x0413: 'G', 0x0414: 'D',
    0x0415: 'E', 0x0416: 'Zh', 0x0417: 'Z', 0x0418: 'I', 0x0419: 'Y', 0x041A: 'K', 0x041B: 'L', 0x041C: 'M',
    0x041D: 'N', 0x041E: 'O', 0x041F: 'P', 0x0420: 'R', 0x0421: 'S', 0x0422: 'T', 0x0423: 'U', 0x0424: 'F',
    0x0425: 'Kh', 0x0426: 'Ts', 0x0427: 'Ch', 0x0428: 'Sh', 0x0429: 'Shch', 0x042A: '', 0x042B: 'Y', 0x042C: '',
    0x042D: 'E', 0x042E: 'Yu', 0x042F: 'Ya', 0x0430: 'a', 0x0431: 'b', 0x0432: 'v', 0x0433: 'g', 0x0434: 'd',
    0x0435: 'e', 0x0436: 'zh', 0x0437: 'z', 0x0438: 'i', 0x0439: 'y', 0x043A: 'k', 0x043B: 'l', 0x043C: 'm',
    0x043D: 'n', 0x043E: 'o', 0x043F: 'p', 0x0440: 'r', 0x0441: 's', 0x0442: 't', 0x0443: 'u', 0x0444: 'f',
    0x0445: 'kh', 0x0446: 'ts', 0x0447: 'ch', 0x0448: 'sh', 0x0449: 'shch', 0x044A: '', 0x044B: 'y', 0x044C: '',
    0x044D: 'e', 0x044E: 'yu', 0x044F: 'ya', 0x0451: 'e', 0x0452: 'dj', 0x0454: 'ye', 0x0456: 'i', 0x0457: 'yi',
    0x0458: 'j', 0x0459: 'lj', 0x045A: 'nj', 0x045B: 'c', 0x045E: 'u', 0x045F: 'dz', 0x0490: 'G', 0x0491: 'g'}
_LOOKALIKE_LETTERS = {
    0x00C6: 'Ae', 0x00D0: 'D', 0x00D8: 'O', 0x00DE: 'Th', 0x00E6: 'ae', 0x00F0: 'd', 0x00F8: 'o', 0x00FE: 'th',
    0x0110: 'D', 0x0111: 'd', 0x0126: 'H', 0x0127: 'h', 0x0131: 'i', 0x0141: 'L', 0x0142: 'l', 0x0152: 'Oe',
    0x0153: 'oe', 0x0166: 'T', 0x0167: 't', 0x0180: 'b', 0x019A: 'l', 0x0268: 'i', 0x0289: 'u', 0x0391: 'A',
    0x0392: 'B', 0x0395: 'E', 0x0396: 'Z', 0x0397: 'H', 0x0399: 'I', 0x039A: 'K', 0x039C: 'M', 0x039D: 'N',
    0x039F: 'O', 0x03A1: 'P', 0x03A4: 'T', 0x03A5: 'Y', 0x03A7: 'X', 0x03B1: 'a', 0x03B2: 'b', 0x03B3: 'y',
    0x03B5: 'e', 0x03B7: 'n', 0x03B9: 'i', 0x03BA: 'k', 0x03BD: 'v', 0x03BF: 'o', 0x03C1: 'p', 0x03C4: 't',
    0x03C5: 'u', 0x03C7: 'x', 0x03C9: 'w', 0x03F2: 'c', 0x03F3: 'j', 0x03F9: 'C', 0x0405: 'S', 0x0406: 'I',
    0x0408: 'J', 0x0410: 'A', 0x0412: 'B', 0x0415: 'E', 0x041A: 'K', 0x041C: 'M', 0x041D: 'H', 0x041E: 'O',
    0x0420: 'P', 0x0421: 'C', 0x0422: 'T', 0x0423: 'Y', 0x0425: 'X', 0x0430: 'a', 0x0432: 'b', 0x0433: 'r',
    0x0435: 'e', 0x043A: 'k', 0x043C: 'm', 0x043D: 'h', 0x043E: 'o', 0x043F: 'n', 0x0440: 'p', 0x0441: 'c',
    0x0442: 't', 0x0443: 'y', 0x0445: 'x', 0x044C: 'b', 0x0451: 'e', 0x0455: 's', 0x0456: 'i', 0x0458: 'j',
    0x04AE: 'Y', 0x04AF: 'y', 0x04BA: 'H', 0x04BB: 'h', 0x04C0: 'I', 0x04CF: 'l', 0x0501: 'd', 0x051A: 'Q',
    0x051B: 'q', 0x051C: 'W', 0x051D: 'w'}
# v10 (BL-172): Latin letters that are not the ASCII letter they look like and that no normalisation folds (NFKD
# leaves them as they are): the IPA and phonetic small capitals (ʟ, ᴀ, ꜱ), the script g (ɡ, U+0261: "Uɡo" released a
# journal entry whole on 1.5.3), dotless j, alpha, iota and v with hook, and six Armenian letters that are Latin to the
# eye. Each is the Unicode name's own letter ("LATIN LETTER SMALL CAPITAL L", "LATIN SMALL LETTER SCRIPT G"), pinned
# here rather than read from `unicodedata` at import, so the table cannot move with the Python build.
_LOOKALIKE_LATIN = {
    0x0261: 'g', 0x0262: 'g', 0x026A: 'i', 0x0274: 'n', 0x0280: 'r', 0x028F: 'y', 0x0299: 'b', 0x029C: 'h',
    0x029F: 'l', 0x1D00: 'a', 0x1D04: 'c', 0x1D05: 'd', 0x1D07: 'e', 0x1D0A: 'j', 0x1D0B: 'k', 0x1D0D: 'm',
    0x1D0F: 'o', 0x1D18: 'p', 0x1D1B: 't', 0x1D1C: 'u', 0x1D20: 'v', 0x1D21: 'w', 0x1D22: 'z', 0xA730: 'f',
    0xA731: 's', 0xA7AF: 'q', 0x0237: 'j', 0x0251: 'a', 0x0269: 'i', 0x028B: 'v',
    0x0585: 'o', 0x057D: 'u', 0x0570: 'h', 0x0578: 'n', 0x0581: 'g', 0x0566: 'q'}
_LOOKALIKE_LETTERS.update(_LOOKALIKE_LATIN)
_SCRIPTED = re.compile("[" + "".join(re.escape(chr(cp)) for cp in sorted(set(_TRANSLITERATION) | set(_LOOKALIKE_LETTERS)))
                       + "]")
_LEET = {"0": "o", "3": "e", "4": "a", "5": "s", "7": "t", "8": "b", "9": "g", "@": "a", "$": "s", "!": "i"}
_LEET_CHARS = frozenset(_LEET) | {"1", "|"}
_CHUNK = re.compile(r"\S+")
_EDGE_PUNCTUATION = ".,;:?\"'()[]{}<>"
#: The shortest word _deleeted reads (v10; four before). A three-character word must open with a letter.
LEET_MIN_CHARS = 3


def _deleeted(text: str, one: str) -> str:
    """The text with every digit or symbol of _LEET (and 1 and | as `one`) read as a letter inside each word of four
    or more characters made only of letters (two at least) and those symbols, edge punctuation aside; other words as
    written. A shorter word ("d1", "m3") or one with any other character (an id, a version) is not a name.
    v10 (BL-172): a word of three characters is read too where it OPENS with a letter (LEET_MIN_CHARS): "Ug0" released
    a journal entry whole on 1.5.3 for a protected "Ugo". One that opens with a digit is a time or an ordinal ("5am",
    "3rd") and stays as written: "5am" would otherwise read as a protected "Sam". Nor one that ends in "!", which is
    an exclamation after a two-letter word ("Ha!", "Ma!", review R-B172 C), not a name ending in i."""
    table = dict(_LEET, **{"1": one, "|": one})

    def word(match):
        value = match.group(0)
        core = value.strip(_EDGE_PUNCTUATION)
        if (len(core) < LEET_MIN_CHARS or (len(core) < 4 and (not core[0].isalpha() or core[-1] == "!"))
                or sum(ch.isalpha() for ch in core) < 2 or _LEET_CHARS.isdisjoint(core)
                or not all(ch.isalpha() or ch in _LEET_CHARS for ch in core)):
            return value
        return value.replace(core, "".join(table.get(ch, ch) for ch in core))
    return _CHUNK.sub(word, text)


# v8: a word broken across a line by a hyphen ("Ostwyn-" at a line end, "del" on the next) reads whole as well.
_LINE_END_HYPHEN = re.compile(r"(?<=[^\W\d_])-[ \t]*\r?\n[ \t]*(?=[^\W\d_])")


def _readings(text: str):
    """The text as written, then each further reading v7 adds that differs from it (see above); since v8 the same
    readings of the text with every word broken at a line-end hyphen joined again; since v10 (BL-172) the same
    readings of the text with a right-to-left override undone and with letters spaced apart closed up, and the
    Cyrillic ё also as "yo" and Japanese kana and Korean Hangul in Latin letters (each below), each also on the text
    as it renders (_rendered)."""
    yield text
    seen = {text}
    bases = [text]
    if "\n" in text and _LINE_END_HYPHEN.search(text):
        bases.append(_LINE_END_HYPHEN.sub("", text))
    rendered = _rendered(text)
    if rendered not in bases:
        bases.append(rendered)
    for reader in (_overrides_undone, _spacing_closed):
        for base in list(bases):
            read = reader(base)
            if read is not None and read not in bases:
                bases.append(read)
    further = bases[1:]
    for base in bases:
        if _SCRIPTED.search(base):
            decomposed = unicodedata.normalize("NFKD", base)
            further += [decomposed.translate(_TRANSLITERATION), decomposed.translate(_LOOKALIKE_LETTERS)]
            yo = _yo_spelled(base)
            if yo is not None:
                further.append(unicodedata.normalize("NFKD", yo).translate(_TRANSLITERATION))
        romanized = _romanized(base)
        if romanized is not None:
            further.append(romanized)
        if not _LEET_CHARS.isdisjoint(base):
            further += [_deleeted(base, "i"), _deleeted(base, "l")]
    for reading in further:
        if reading not in seen:
            seen.add(reading)
            yield reading


# --- v10 (BL-172): readings for the short forms set 6 still released whole on 1.5.3 -----------------------------------
# Lane FG (10 Oct) re-ran the IF-6 set-6 gate with permissive labels: 16 of 75 journal entries naming a protected person
# only by a short form were released whole by the journal-entry kind. Five of the ten classes are a way of WRITING a
# name the readings above did not undo; each reading below only adds a reading, so nothing matched before is lost.
#
# A right-to-left override (U+202E) shows the letters after it in reverse until a pop (U+202C), the end of the line
# or the end of the text: "\u202eovI\u202c" renders as "Ivo". The override itself is read through (_IGNORABLE), which
# left the letters backwards. This reading puts each overridden run back in the order the reader sees.
_RIGHT_TO_LEFT_OVERRIDE = "\u202e"
# Review R-B172 (A): `normalized` reads entities as rendered and drops invisible characters, but the readings above
# ran on the raw text, so "&#x202E;oeT&#x202C;", "T&nbsp;e&nbsp;o" (or any other space, or a zero-width space, between
# the letters), half-width katakana and decomposed or compatibility Hangul jamo released. They also run on the text as
# it renders: entities decoded, every ignorable dropped except the bidi controls the override reading needs, and NFKC
# (spaces to a space, half-width kana to full width, jamo composed into syllables).
_IGNORABLE_NOT_BIDI = {cp: None for cp in _IGNORABLE if not (0x202A <= cp <= 0x202E or 0x2066 <= cp <= 0x2069)}


def _rendered(text: str) -> str:
    """The text as it renders, for the v10 readings (above)."""
    return unicodedata.normalize("NFKC", html.unescape(text).translate(_IGNORABLE_NOT_BIDI))

_OVERRIDDEN = re.compile("\u202e([^\u202c\u2069\n]*)(?:\u202c|\u2069|(?=\n)|\\Z)")


def _overrides_undone(text: str):
    """The text with every right-to-left-overridden run in display order, or None when it has no override."""
    if _RIGHT_TO_LEFT_OVERRIDE not in text:
        return None
    return _OVERRIDDEN.sub(lambda match: match.group(1)[::-1], text)


# Letters spaced apart ("T e o", "T. e. o", "T-e-o"): three or more single letters in a row, each apart from the next by
# spaces or by one dot, hyphen, underscore, middle dot or asterisk, read closed up ("Teo"). Two are not: a pair of
# single letters is an initial and a word as often as a name ("a I"), and a two-letter name takes no bare match.
_SPACED_LETTERS = re.compile(r"(?<![^\W_])[^\W\d_](?:(?:[ \t]+|[ \t]*[.\-_·*][ \t]*)[^\W\d_](?![^\W_])){2,}")
_NOT_A_LETTER = re.compile(r"[\W\d_]+")


def _spacing_closed(text: str):
    """The text with every run of spaced-apart single letters closed up, or None when it has none."""
    if not _SPACED_LETTERS.search(text):
        return None
    return _SPACED_LETTERS.sub(lambda match: _NOT_A_LETTER.sub("", match.group(0)), text)


def _yo_spelled(text: str):
    """The text with the Cyrillic ё written "yo" (Лёва, Lyova), or None when it has none: the transliteration
    above reads it as a plain e (Leva), the way NFKD decomposes it, which is not how a diminutive is written in
    Latin."""
    if "ё" not in text and "Ё" not in text:
        return None
    return text.replace("ё", "yo").replace("Ё", "Yo")


# Japanese katakana and Korean Hangul in Latin letters. A name from another language is written in katakana in Japanese
# ("テオくん" for Teo with an honorific) and in Hangul in Korean ("카이랑" for Kai with a particle), so neither script's
# reading ever held the Latin name. Each run of katakana is read as one capitalised word in Hepburn spelling (katakana
# is how Japanese writes a foreign name); each Hangul word as a capitalised word in Revised Romanization and, where it
# ends in a particle, once more without it (the name). Only a word of ROMANIZED_MIN_CHARS Latin letters or more is
# kept, and hiragana is read as a space: one kana or one Hangul syllable is a particle or a common word as often as a
# name ("は" ha, "の" no, "나" na, "도" do), and a two-letter Latin name would otherwise be found in every such text.
# The cost that stays: a Korean or katakana word of three letters or more that spells a protected Latin name ("한",
# han) withholds where that name would.
# Han characters are read as a space (_romanized). A long vowel mark is read through; a small tsu doubles the next
# consonant.
_KANA = dict(zip(
    "アイウエオカキクケコガギグゲゴサシスセソザジズゼゾタチツテトダヂヅデドナニヌネノハヒフヘホバビブベボパピプペポ"
    "マミムメモヤユヨラリルレロワヰヱヲンヴ",
    ("a i u e o ka ki ku ke ko ga gi gu ge go sa shi su se so za ji zu ze zo ta chi tsu te to da ji zu de do "
     "na ni nu ne no ha hi fu he ho ba bi bu be bo pa pi pu pe po ma mi mu me mo ya yu yo ra ri ru re ro "
     "wa wi we o n vu").split()))
_SMALL_Y = {"ャ": "a", "ュ": "u", "ョ": "o"}
_SMALL_VOWEL = {"ァ": "a", "ィ": "i", "ゥ": "u", "ェ": "e", "ォ": "o", "ヮ": "a"}
_KANA_RUN = re.compile("[\u3041-\u3096\u309d\u309e\u30fc]+|[\u30a1-\u30fa\u30fc-\u30fe]+")
ROMANIZED_MIN_CHARS = 3
_HANGUL_WORD = re.compile("[\uac00-\ud7a3]+")
_HAN_RUN = re.compile("[\u3005-\u3007\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f]+")
_HANGUL_INITIAL = "g kk n d tt r m b pp s ss - j jj ch k t p h".split()
_HANGUL_VOWEL = "a ae ya yae eo e yeo ye o wa wae oe yo u wo we wi yu eu ui i".split()
_HANGUL_FINAL = ("", "k", "k", "k", "n", "n", "n", "t", "l", "k", "m", "p", "l", "l", "p", "l", "m", "p", "p", "t",
                 "t", "ng", "t", "t", "k", "t", "p", "t")
# Particles and the two honorifics a Korean name takes: with, and, to, of, topic, subject, object, also, only.
_HANGUL_PARTICLES = tuple(sorted(
    ("이랑", "랑", "하고", "에게", "한테", "께서", "께", "에서", "으로", "로", "은", "는", "이", "가", "을", "를", "의", "에",
     "와", "과", "도", "만", "씨", "님", "아", "야", "한테서", "에게서", "처럼", "보다"), key=len, reverse=True))


def _katakana_latin(run: str) -> str:
    """One run of kana in Hepburn spelling (hiragana is read as the katakana it pairs with)."""
    out, double = "", False
    for ch in run:
        code = ord(ch)
        if 0x3041 <= code <= 0x3096:
            ch = chr(code + 0x60)
        if ch == "ッ":
            double = True
            continue
        if ch == "ー" or ch in "ヽヾ":
            continue
        if ch in _SMALL_Y and out:
            out = (out[:-1] if out.endswith(("shi", "chi", "ji")) else out[:-1] + "y") + _SMALL_Y[ch]
            continue
        if ch in _SMALL_VOWEL:
            if out and out[-1] in "aeiou":
                out = (out[:-1] + "w" if out[-1] == "u" and (len(out) == 1 or out[-2] not in "fvtsd") else out[:-1])
            out += _SMALL_VOWEL[ch]
            continue
        syllable = _KANA.get(ch, "")
        if double and syllable and syllable[0] not in "aeiou":
            syllable = syllable[0] + syllable
        double = False
        out += syllable
    return out


def _hangul_latin(word: str) -> str:
    """One Hangul word in Revised Romanization (finals in their simple Latin form)."""
    out = []
    for ch in word:
        index = ord(ch) - 0xAC00
        initial, vowel, final = index // 588, (index % 588) // 28, index % 28
        out.append(_HANGUL_INITIAL[initial].replace("-", "") + _HANGUL_VOWEL[vowel] + _HANGUL_FINAL[final])
    return "".join(out)


def _hangul_words(word: str) -> str:
    """A Hangul word as one or more capitalised Latin words: the word, and the word less each particle, or two, that
    can end it (카이랑: Kairang, Kai, Ka; 카이씨랑: also Kaissi); a word that opens with ㄹ also with an l (Korean
    writes L and R alike)."""
    stems, last = [word], [word]
    for _ in range(2):
        last = [stem[:-len(p)] for stem in last for p in _HANGUL_PARTICLES if stem.endswith(p) and len(stem) > len(p)]
        stems += [stem for stem in last if stem not in stems]
    latin = [_hangul_latin(each) for each in stems]
    if (ord(word[0]) - 0xAC00) // 588 == _HANGUL_INITIAL.index("r"):
        latin += ["l" + each[1:] for each in latin]
    return " ".join(each.capitalize() for each in latin if len(each) >= ROMANIZED_MIN_CHARS) or " "


def _romanized(text: str):
    """The text with its kana and Hangul in Latin letters (above), or None when it has neither."""
    kana, hangul = _KANA_RUN.search(text), _HANGUL_WORD.search(text)
    if kana is None and hangul is None:
        return None
    if kana is not None:
        def kana_word(match):
            run = match.group(0)
            if not 0x30A1 <= ord(run[0]) <= 0x30FE:
                return " "                                                   # hiragana: grammar, not a foreign name
            latin = _katakana_latin(run)
            return f" {latin.capitalize()} " if len(latin) >= ROMANIZED_MIN_CHARS else " "
        text = _KANA_RUN.sub(kana_word, text)
    if hangul is not None:
        text = _HANGUL_WORD.sub(lambda match: _hangul_words(match.group(0)), text)
    # Han characters carry no Latin name, and set off by the spaces above a run of them would be a whole token the
    # text as written never has (the fourth round's rule finds a name in such a run, and only it): read as a space.
    return _HAN_RUN.sub(" ", text)


# --- v8 (N6, D7): the shapes two blind sets still found released whole on 2 Oct ------------------------------------
# Blind sets 3 and 5 (independent authors, invented people) released 45 journal entries whole under v7, each naming a
# protected person only by a form v7 did not know. Each class below is one of those shapes, pinned with coined names in
# every kind a share can release (tests/permissions_v2/test_entity_boundary_v8.py).
#
# A short name (the words v5 reads: a short alias, a journal's three-letter name word), ending in a vowel:
_V8_FINNISH = ("n", "lla", "lle", "lta", "ssa", "sta", "ksi")            # genitive and locative cases: Uvon, Ayusta
_V8_HUNGARIAN = ("nak", "nek", "nal", "nel", "val", "vel", "hoz", "hez", "tol", "rol", "bol", "ban", "ben", "ert")
_V8_IBERIAN = ("zinho", "zinha", "zito", "zita", "cito", "cita", "quinho", "quinha")   # Portuguese, Spanish: Lequinha
# Any short name of three letters:
_V8_FAMILY = ("ek", "eknel", "eknek", "ekhez", "ekkel", "ektol", "eket", "ekre", "ekben",   # Hungarian family: Iluek
              "eknal", "eknak", "ekhoz", "ekkal", "ekban")                                # back-vowel harmony: -eknal
_V8_DUTCH = ("tje", "tjes", "je", "jes", "pje", "pjes", "kje", "kjes")     # Dompje
_V8_DUTCH_DOUBLED = ("etje", "etjes")                                     # after the last consonant doubled: Bemmetje
_V8_BASQUE = ("txu", "txo", "tto", "txi")                                 # Iletxu
_V8_HONORIFICS = ("chan", "kun", "sama", "san", "chin")                   # one word with the name: Suochan
_V8_IBERIAN_CONSONANT = ("cito", "cita", "zinho", "zinha", "inho", "inha")  # after a consonant (-ito, -ita are v5's)
# On the stem of a three-letter name ending in a vowel after a consonant (Ava: av-), beside v5's case endings:
_V8_STEM_CASE = ("a", "ey", "ei", "oi", "os", "ai")    # Icelandic Era (Eri); Russian Taei; Romanian Avei; Lithuanian Agos, Alai
_V8_POSSESSIVE = ("in", "ina", "ine", "inu", "ino", "iny", "ini", "inom", "inoj", "inoi", "inoy", "inou", "inog", "inogo",
                  "inomu", "inych", "inykh", "inym", "inim", "inoyu", "inoiu")  # possessive adjectives: Abine, Avine, Tainogo
_V8_STEM_DIMINUTIVES = (
    "ute", "utes", "yte", "ytes", "ele", "eles", "uke", "ukas",           # Lithuanian: Alute, Alutes
    "ica", "uca", "uta",                                                  # Romanian
    "etto", "etta", "ello", "ella", "uccio", "uccia",                     # Italian (a g or c stem takes an h first: Ighetto)
    "inho", "inha", "illo", "ucho", "ucha",                               # Iberian
    *(d + e for d in ("k", "enk", "echk", "ochk", "ushk", "ink", "ick", "eck", "usk", "unk") for e in ("oi", "ei")))
# Greek diminutives on the stem of any three-letter name ending in a vowel (Zia: zi-; v7 reads Greek ου as "oy").
_V8_GREEK = ("oula", "oulas", "oyla", "oylas", "oulis", "oylis", "itsa", "itsas", "akis", "aki")
# Two-letter English words common enough that their s-form is an ordinary word written in lower case ("has", "ups").
_COMMON_TWO_LETTER = frozenset(
    "ad ah am an as at aw ax be by do eh em en er ex go ha he hi hm ho id if in is it la lo ma me mi mm my no of oh ok "
    "on or ow ox pa pi re so ti to uh um up us we ya ye yo".split())
# The k of a Slavic diminutive on v5's stem forms (Ezka, Taechka): such a form also withholds in lower case.
_DIMINUTIVE_MARKS = ("k", "enk", "echk", "ochk", "ushk", "ink", "ick", "eck", "usk", "unk")


# English words that follow a word without making it a possessor: an ordinary plural or verb ("Rays of light", "the
# eds is", "the otis were late") and a place name ("News from Iran.") end a phrase or come before one of these, while a
# genitive comes before what it owns ("Uvon ladder", "Amas car", "jos hammer") or a postposition ("Akon kanssa").
_FUNCTION_WORDS = frozenset("""
    a an the this that these those some any each every no all both either neither other another such
    i me my mine we us our ours you your yours he him his she her hers it its they them their theirs one ones
    who whom whose which what there here
    is am are was were be been being have has had having do does did done will would shall should can could may might
    must ought get gets got
    of in on at to for from with by about as into onto over under after before between through during without within
    against among around near off up down out upon across along behind beyond toward towards via per than like unlike
    and or but nor so yet if then because while when where though although unless until since whether
    not also too very just only even still again later ago now soon once ever never always often already instead
""".split())


def v8_forms(term: str) -> tuple:
    """(proper, named, lower, genitive): the forms v8 adds for one short protected word (two or three ASCII letters).

    - proper: withhold where written as a proper noun (v5's place), for every such name, English word or not;
    - named: withhold wherever capitalised (v6's place), for a name that is not an English word, less English words;
    - lower: withhold written in lower case as well, for a name that is not an English word: a form on a foreign ending
      of three letters or more (Finnish and Hungarian cases, Dutch, Basque, Greek and Iberian diminutives,
      honorifics) or a Slavic k-diminutive (ezka), never an English word of up to four letters. Not the -es plural,
      possessive adjectives or Romance diminutives: in lower case they make English words of five letters or more,
      which no list here holds ("loses", "urine", "amino");
    - genitive: (any, proper, opening, lower) sets of a genitive that withholds only where the next word is not an
      English function word (_genitive_hits): the Finnish genitive (Uvon, Akon), anywhere for a name that is not an
      English word and as a proper noun for one that is; and the s-form, a possessive without its apostrophe, where it
      opens a sentence (Amas car) for any three-letter name, and in lower case (jos hammer) for a three-letter
      name that is not an English word and a two-letter name that is not a common one ("ha" makes "has").
    A two-letter name ending in a vowel takes the Iberian endings (Lequinha), one with no vowel only an s (Zrs). Left
    out, because on a short name they make other names: Finnish and Hungarian endings after a consonant (Melissa,
    Robert, Robin), Finnish endings on a two-letter name (Malta), and an -e on any stem (Lee)."""
    none = frozenset()
    if not (2 <= len(term) < SHORT_TERM_CHARS and term.isascii() and term.isalpha()):
        return none, none, none, (none, none, none, none)
    english = term in WORDS_2_3
    proper, lower = set(), set()
    possessive = {term + "s"} - WORDS_2_3 - WORDS_ENDING_S_3_4
    if len(term) == 2:
        if _VOWELS.isdisjoint(term):
            proper.add(term + "s")                                        # Zrs
        elif term[-1] in _VOWELS:
            proper.update(term + ending for ending in _V8_IBERIAN)        # Lequinha
            if not english:
                lower.update(proper)
        poss_lower = possessive if term not in _COMMON_TWO_LETTER and not _VOWELS.isdisjoint(term) else set()
        named = none if english else frozenset(proper) - _ENGLISH_UP_TO_4
        return (frozenset(proper), named, frozenset(lower) - _ENGLISH_UP_TO_4,
                (none, none, none, frozenset(poss_lower)))
    stem = term[:2]
    genitive = set()
    if term[-1] in _VOWELS:
        genitive = {term + "n"} - _ENGLISH_UP_TO_4                        # Uvon; not Eve's "even"
        on_name = _V8_FINNISH[1:] + _V8_HUNGARIAN + _V8_FAMILY + _V8_DUTCH + _V8_BASQUE + _V8_HONORIFICS + _V8_IBERIAN
        proper.update(term + ending for ending in on_name)
        proper.update(stem + ending for ending in _V8_GREEK)
        lower.update(term + ending for ending in on_name if len(ending) >= 3)
        lower.update(stem + ending for ending in _V8_GREEK)
        if term[1] not in _VOWELS:                                        # Ava, Igo: a consonant stem
            proper.update(stem + ending for ending in _V8_STEM_CASE + _V8_POSSESSIVE + _V8_STEM_DIMINUTIVES)
            if stem[-1] in "gc":                                          # Igo: Ighetto, Ighino
                proper.update(stem + "h" + ending for ending in ("etto", "etta", "ello", "ella", "ino", "ina", "i", "e"))
            lower.update(form for form in inflected_forms(term)
                         if form[2:].startswith(_DIMINUTIVE_MARKS) and len(form) - 2 >= 2)
    else:
        on_name = _V8_FAMILY + _V8_DUTCH + _V8_BASQUE + _V8_HONORIFICS + _V8_IBERIAN_CONSONANT
        proper.update(term + ending for ending in on_name)
        if term[-2] in _VOWELS and term[-1] not in _UNDOUBLED:
            proper.update(term + term[-1] + ending for ending in _V8_DUTCH_DOUBLED)
        if term[-1] in "sxz":
            proper.add(term + "es")                                       # a family plural: Toses
        lower.update(form for form in proper if len(form) - len(term) >= 3 and not form.endswith("es"))
    proper.discard(term)
    named = none if english else frozenset(proper) - _ENGLISH_UP_TO_4
    lower = none if english else frozenset(form for form in lower if len(form) >= 4) - _ENGLISH_UP_TO_4
    genitive_any, genitive_proper = (none, frozenset(genitive)) if english else (frozenset(genitive), none)
    return (frozenset(proper), named, lower,
            (genitive_any, genitive_proper, frozenset(possessive), none if english else frozenset(possessive)))


@_per_boundary
def _v8_short(short_terms: frozenset) -> tuple:
    """v8_forms over these short words: (proper, named, lower, (genitive any, proper, opening, lower))."""
    sets = [set() for _ in range(7)]
    for term in short_terms:
        proper, named, lower, genitive = v8_forms(term)
        for index, forms in enumerate((proper, named, lower, *genitive)):
            sets[index] |= forms
    frozen = [frozenset(forms) for forms in sets]
    return frozen[0], frozen[1], frozen[2], tuple(frozen[3:])


_SENTENCE_BREAK = re.compile(r"[.!?;:\n]")


def _genitive_hits(text: str, genitive: tuple) -> bool:
    """Whether a genitive form of v8_forms stands where it is read as one (see there): followed by a word, in the same
    sentence, that is not an English function word. (In a names-only column every form counts: _reading_hits.)"""
    any_place, proper_only, opening, lower_only = genitive
    raw = unicodedata.normalize("NFKD", html.unescape(text).translate(_IGNORABLE))
    raw = "".join(ch for ch in raw if unicodedata.category(ch) not in {"Mn", "Mc", "Me", "Cf"})
    words = list(WORDS.finditer(raw))
    prose = any(match.group(0)[0].islower() for match in words)
    for index, match in enumerate(words):
        word = match.group(0)
        token = skeleton(word)
        if token not in any_place and token not in proper_only and token not in opening and token not in lower_only:
            continue
        following = words[index + 1] if index + 1 < len(words) else None
        if following is None or _SENTENCE_BREAK.search(raw, match.end(), following.start()):
            continue
        after = following.group(0)
        if not any(ch.isalpha() for ch in after) or after.casefold() in _FUNCTION_WORDS:
            continue
        if word[0].islower():
            place = "lower"
        elif prose and (len(word) > 1 and word.isupper() or _SENTENCE_START.search(
                raw, max(0, match.start() - _OPENING_WINDOW), match.start())):
            place = "caps" if len(word) > 1 and word.isupper() else "opening"
        else:
            place = "proper"
        if (token in any_place or (token in proper_only and place == "proper") or (token in opening and place == "opening")
                or (token in lower_only and place == "lower")):
            return True
    return False


# A long name (a part of four letters or more: a first name, a surname, a long alias) is matched whole anywhere when it
# is a whole term, and as a whole word when it is a part; neither reads an ending or a stem change ("Hallowmeers",
# "Ilmaraksen", "Vasquinzinho", "Torpon", a first name written in Cyrillic and declined). v8 compares long words under
# a loose spelling (the same letters whatever the language or transliteration: ph and f, c and k, w and v, y and i, the
# Russian yu and u, a doubled letter once) and withholds, where written as a proper noun:
#   - the word with an ending (_LONG_ENDINGS; a doubled letter read once also gives Finnish gradation: Torppo, Torpon);
#   - a word that starts with its stem (the word less a last vowel, s or m: Ilmaras, Ilmaraksen; Vasquim, Vasquinzinho),
#     when the stem keeps five letters or more and at most seven letters follow it;
#   - for a name ending in -ya or -ja (Taya: how Russian and Serbian soft-stem names transliterate), v5's and
#     v8's stem forms on what precedes it (Taechka, Taei, Tainogo).
# Not "ch" and "k": that makes another name a form ("Ulricha", Ulrich's genitive, would read as Ulrike's).
_LOOSE_PAIRS = (("ph", "f"), ("th", "t"), ("kh", "h"), ("ck", "k"), ("qu", "k"), ("q", "k"), ("x", "ks"), ("w", "v"),
                ("yu", "u"), ("ya", "a"), ("ye", "e"), ("yo", "o"), ("y", "i"), ("j", "i"))
_C_NOT_CH = re.compile(r"c(?!h)")
_DOUBLED_LETTER = re.compile(r"(.)\1+")
_LONG_ENDINGS = ("s", "es", "n", "en", "in", "a", "e", "i", "o", "u", "y", "ie", "lla", "lle", "lta", "ssa", "sta", "ksi",
                 "na", "ta", "ova", "ovi", "ovo", "em", "om", "ak", "ek", "nak", "nek", "val", "vel", "hoz", "hez", "nal",
                 "nel", "tol", "ban", "ben", "ei", "ul", "ului", "as", "is", "us", "os", "ui", "ai", "ou", "ita", "ito",
                 "ina", "ino", "inho", "inha", "zinho", "zinha", "tje", "je", "pje", "ke", "ka", "ko", "chen", "lein",
                 "sen", "ksen")
_LONG_STEM_FINALS = frozenset("aeiouysm")
_LONG_PREFIX_MIN = 5
_LONG_PREFIX_TAIL = 7


def _loose(word: str) -> str:
    """One skeleton word with the spellings that differ between languages and transliterations made the same (v8):
    ph and f, th and t, Russian kh and h, ck, q, qu and c (not in ch) and k, x and ks, w and v, Russian yu, ya, ye, yo
    and u, a, e, o, y and j and i, and a doubled letter read once."""
    for old, new in _LOOSE_PAIRS:
        word = word.replace(old, new)
    return _DOUBLED_LETTER.sub(r"\1", _C_NOT_CH.sub("k", word))


def loose(word: str) -> str:
    """`_loose`. NR175: it is given the words of the texts it reads (`_long_tokens`), so its answer is remembered only
    inside a `one_pass` scope, beside `normalized`'s (`_Normalizer`), and nowhere else."""
    memory = _PASS_NORMALIZER.get()
    if memory is None or type(word) is not str or not memory.usable():
        return _loose(word)
    found = memory.loose.get(word)
    if found is None:
        found = _loose(word)
        memory.keep(memory.loose, word, found)
    return found


@_per_boundary
def _v8_long(parts: frozenset) -> tuple:
    """(loose forms, loose stems, soft-stem forms) of these name parts (see above)."""
    forms, stems, soft = set(), set(), set()
    for part in parts:
        if not (part.isascii() and part.isalpha()) or len(part) < SHORT_TERM_CHARS:
            continue
        key = loose(part)
        if len(key) >= SHORT_TERM_CHARS:
            forms.update(loose(part + ending) for ending in _LONG_ENDINGS)
            stem = key[:-1] if part[-1] in _LONG_STEM_FINALS else key
            if len(stem) >= _LONG_PREFIX_MIN:
                stems.add(stem)
            if part.endswith("nen") and len(part) >= 6:                  # Finnish -nen: Virtanen, Virtasen
                stems.add(loose(part[:-3] + "s"))
        if part.endswith(("ya", "ja")) and len(part) >= 4:
            base = part[:-2]
            soft.update(base + ending for ending in _VOWEL_STEM_CASE + _VOWEL_STEM_DIMINUTIVES + _V8_STEM_CASE
                        + _V8_POSSESSIVE + _V8_STEM_DIMINUTIVES)
    return frozenset(forms), tuple(sorted(stem for stem in stems if len(stem) >= _LONG_PREFIX_MIN)), frozenset(soft - parts)


def _long_tokens(tokens, forms: frozenset, stems: tuple) -> set:
    """The tokens that are a long name's ending or stem form under the loose spelling (case and place not read)."""
    if not forms and not stems:
        return set()
    hits = set()
    for token in tokens:
        if len(token) < SHORT_TERM_CHARS or not token.isalpha():
            continue
        key = loose(token)
        if key in forms or any(key.startswith(stem) and len(key) - len(stem) <= _LONG_PREFIX_TAIL for stem in stems):
            hits.add(token)
    return hits


# --- v10 (BL-172): the forms set 6 still released whole on 1.5.3 -----------------------------------------------------
# The other five classes lane FG found are forms of a short name the endings above do not make, and two of them are
# forms of a name that is also a short English word ("lev", "kai", "pol" are in english_short_words), whose forms
# v5–v8 read only as a proper noun, so a sentence's first word released ("Льва не было дома", "Kaitsu tuli"). Each form
# below is no English word and no common given name (common_given_names: owner ruling of 10 Oct, review R-B172) and
# has a shape English does not write (a consonant pair with no vowel, "yo" inside a name, a Finnish pet ending, an
# Irish or Welsh mutation), so it withholds wherever it is written with a capital first letter and not in capitals
# (v10_titled_tokens: "DNA" is an acronym, not "Dan"), and in a people column:
#   - the Slavic fleeting vowel: a three-letter name with e between two consonants drops it before a case ending
#     (Lev: Lva, Lvu, Lvom, Lve; Polish Lew: Lwa, Lwem). A long name ending in e and a consonant does the same
#     (Marek: Marka; Pavel's Pavla is also a given name, so it is not read), where written as a proper noun as the
#     other long forms are;
#   - the Russian ё-diminutive of such a name and its cases (Lev: Lyova, Lyove, Lyovochka; Ljova, Liova);
#   - the Finnish pet endings on a three-letter name ending in a vowel, and their commonest cases (Kai: Kaitsu,
#     Kaitsun, Kaikka); on a two-letter name they make other names and words (Pippa, Nikki, Tikka, Mokka);
#   - the Irish and Welsh mutations of a name's first letter and the Irish slender genitive (Pól: Phóil; Dai: Ddai;
#     Pedr: Mhedr), and the Irish eclipsis, which is written in lower case before the capital (bPól, bPóil, nDai), so
#     it withholds where a word is written that way (v10_eclipsed_tokens; review R-B172 B: in any case it made MBA a
#     form of Ba and NGO one of Go), and in a people column in any case. Lenition is read alone only where it makes a pair English does not open a word with
#     (bh, dh, fh, gh, mh) and otherwise only with the slender genitive (Phóil, Sheáin, Thoim): "Th", "Ph", "Ch" and
#     "Sh" alone would make Theo of Teo and Phil of Pil, and the slender genitive alone Bein of Ben and Kein of Ken.
_FLEETING_ENDINGS = ("a", "u", "e", "y", "i", "om", "em", "ou", "ovi", "owi", "ie", "ym", "ach", "ami")
# A long name drops the e only before these finals (Marek, Pavel, Jacek, Lew): "-er", "-en" and "-et" would make
# Alexandra of Alexander and Petra of Peter.
_FLEETING_FINALS = frozenset("kclvw")
_LONG_FLEETING_ENDINGS = ("a", "u", "om", "em", "iem", "ou", "ovi", "owi", "ym", "ach", "ami", "ovu", "ovo")
_YO = ("yo", "io", "jo")
_YO_ENDINGS = ("a", "e", "u", "y", "i", "oy", "oi", "oj", "ou", "om", "ochka", "ochke", "ochku", "ochki", "ochkoy",
               "ushka", "ushke", "ushku", "ushki", "ushkoy", "chik")
_FINNISH_PET = ("tsu", "tsa", "tsi", "kka", "kki", "kke", "kku", "ppa", "ppe", "ppu")
_FINNISH_PET_CASES = ("", "n", "lle", "lla", "lta", "sta", "ssa", "ksi", "a")
_LENITED = frozenset("bcdfgmpst")
_UNENGLISH_LENITION = frozenset({"bh", "dh", "fh", "gh", "mh"})
_ECLIPSIS = {"b": "m", "c": "g", "d": "n", "f": "bh", "g": "n", "p": "b", "t": "d"}
_WELSH_NASAL = {"p": "mh", "t": "nh", "c": "ngh", "g": "ng"}


def _slender(word: str):
    """The Irish slender genitive of a name ending in a consonant: an i after its last vowel (Pól: Póil, Seán:
    Seáin), or None (a name ending in a vowel, or whose last vowel is already an i)."""
    if word[-1] in _VOWELS:
        return None
    end = max((index for index, ch in enumerate(word) if ch in "aeiou"), default=-1)
    if end < 0 or word[end] == "i":
        return None
    return word[:end + 1] + "i" + word[end + 1:]


def celtic_forms(word: str) -> tuple:
    """(titled, any case): the Irish and Welsh mutations of one skeleton name word (see above)."""
    if len(word) < 2 or not (word.isascii() and word.isalpha()):
        return frozenset(), frozenset()
    titled, any_case = set(), set()
    slender, first = _slender(word), word[0]
    if first in _LENITED and word[1] != "h":
        if first + "h" in _UNENGLISH_LENITION:
            titled.add(first + "h" + word[1:])
        if slender:
            titled.add(first + "h" + slender[1:])
    if first in _ECLIPSIS:
        any_case.update(_ECLIPSIS[first] + each for each in (word, slender) if each)
    if first == "d" and word[1] != "d":
        titled.add("d" + word)                                                            # Welsh soft: Ddai
    if first in _WELSH_NASAL and word[1] != "h":
        titled.add(_WELSH_NASAL[first] + word[1:])
    return frozenset(titled - {word}), frozenset(any_case - {word})


def v10_forms(term: str) -> tuple:
    """(titled, any case): the forms v10 adds for one short protected word (two or three ASCII letters): see above.
    Never the word itself and never an English word of up to four letters."""
    none = frozenset()
    if not (2 <= len(term) < SHORT_TERM_CHARS and term.isascii() and term.isalpha()):
        return none, none
    titled, any_case = set(celtic_forms(term)[0]), set(celtic_forms(term)[1])
    if len(term) == 3 and term[1] == "e" and term[0] not in _VOWELS and term[2] not in _VOWELS:
        stems = {term[0] + term[2]} | ({term[0] + "w"} if term[2] == "v" else set())
        titled.update(stem + ending for stem in stems for ending in _FLEETING_ENDINGS)
        titled.update(term[0] + yo + term[2] + ending for yo in _YO for ending in _YO_ENDINGS)
    if len(term) == 3 and term[-1] in _VOWELS:                     # not on two letters: Pippa, Nikki, Tikka, Mokka
        titled.update(term + pet + case for pet in _FINNISH_PET for case in _FINNISH_PET_CASES)
    return frozenset(titled - {term}) - _ENGLISH_UP_TO_4, frozenset(any_case - {term}) - _ENGLISH_UP_TO_4


@_per_boundary
def _v10_short(short_terms: frozenset) -> tuple:
    """v10_forms over these short words: (titled, any case), less every common given name that is not itself one of
    them (other_peoples_names)."""
    titled, any_case = set(), set()
    for term in short_terms:
        forms = v10_forms(term)
        titled |= forms[0]
        any_case |= forms[1]
    others = other_peoples_names(short_terms)
    return frozenset(titled) - others, frozenset(any_case) - others


def other_peoples_names(own: frozenset) -> frozenset:
    """The common given names (common_given_names, owner ruling of 10 Oct) a v10 form must not be, less the protected
    names it was made from: a generated form never withholds another person's given name (Fen made Fiona, Karel
    Karla, Tung Nhung; review R-B172), while a protected person's own names withhold as names whatever this says."""
    return GIVEN_NAMES - own


@_per_boundary
def _v10_long(parts: frozenset) -> tuple:
    """(proper, any case): the fleeting-vowel and Celtic forms of these long name parts (four letters or more)."""
    proper, any_case = set(), set()
    for part in parts:
        if len(part) < SHORT_TERM_CHARS or not (part.isascii() and part.isalpha()):
            continue
        if part[-2] == "e" and part[-1] in _FLEETING_FINALS and part[-3] not in _VOWELS:
            proper.update(part[:-2] + part[-1] + ending for ending in _LONG_FLEETING_ENDINGS)
        titled, eclipsed = celtic_forms(part)
        proper |= titled
        any_case |= eclipsed
    others = other_peoples_names(parts)
    return frozenset(proper - parts) - others, frozenset(any_case - parts) - others


def v10_titled_tokens(text: str) -> set:
    """The tokens of the words one text writes with a capital first letter and not wholly in capitals (in a text
    with no word in lower case, every capitalised word): where a v10 form withholds."""
    raw = unicodedata.normalize("NFKD", html.unescape(text).translate(_IGNORABLE))
    raw = "".join(ch for ch in raw if unicodedata.category(ch) not in {"Mn", "Mc", "Me", "Cf"})
    words = WORDS.findall(raw)
    prose = any(word[0].islower() for word in words)
    titled = set()
    for word in words:
        if word[0].isupper() and not (prose and len(word) > 1 and word.isupper()):
            titled.update(tokens_of(normalized(word)))
    return titled


def v10_eclipsed_tokens(text: str) -> set:
    """The tokens of the words written as an Irish eclipsis is: a lower-case prefix, then a capital (bPól, nDai)."""
    raw = unicodedata.normalize("NFKD", html.unescape(text).translate(_IGNORABLE))
    raw = "".join(ch for ch in raw if unicodedata.category(ch) not in {"Mn", "Mc", "Me", "Cf"})
    found = set()
    for word in WORDS.findall(raw):
        if word[0].islower() and any(ch.isupper() for ch in word[1:3]):
            found.update(tokens_of(normalized(word)))
    return found


def name_spellings(value) -> tuple:
    """A name as written and, when it has letters of another script (Cyrillic, Greek) or stroked letters, also as v7's
    readings transliterate a text (v8), so the name's Latin spelling, its parts and its forms are matched there."""
    if isinstance(value, str) and _SCRIPTED.search(value):
        latin = unicodedata.normalize("NFKD", value).translate(_TRANSLITERATION)
        if latin != value:
            return (value, latin)
    return (value,)


def split_terms(terms):
    """(short terms, long terms): see SHORT_TERM_CHARS."""
    long_terms = [term for term in terms if len(term) >= SHORT_TERM_CHARS]
    return frozenset(terms).difference(long_terms), long_terms


#: BL-126: an identifier that matches only as itself (letters only) and has this many letters or more is also found
#: where its letters stand in the text as consecutive whole words: the username "samrivers" in "Sam Rivers called."
#: (review T4). Shorter ones are not: "al", "work" and "king" stay found only as themselves (ruling M).
RUN_TOGETHER_MIN_CHARS = 8


def run_together_hits(plain: str, terms: frozenset) -> bool:
    """Whether two or more consecutive words of this normalized text, joined, are one of `terms` (skeletons)."""
    terms = frozenset(term for term in terms if len(term) >= RUN_TOGETHER_MIN_CHARS and term.isalpha())
    if not terms:
        return False
    words = [skeleton(word) for word in WORDS.findall(plain)]
    longest = max(len(term) for term in terms)
    for start, first in enumerate(words):
        joined = first
        for word in words[start + 1:]:
            joined += word
            if len(joined) > longest:
                break
            if joined in terms:
                return True
    return False


def long_possessives(parts: frozenset) -> frozenset:
    """BL-126: the possessive written with no apostrophe of each long name part ("quorras" for "quorra"), read as a
    genitive where it opens a sentence and a word that is not a function word follows ("Quorras car is in the drive.",
    `_genitive_hits`). Written as a proper noun anywhere else it is already one of the part's long forms."""
    return frozenset(part + "s" for part in parts
                     if part.isascii() and part.isalpha() and len(part) >= SHORT_TERM_CHARS and not part.endswith("s"))


@_per_boundary
def unspaced_terms(terms: frozenset) -> frozenset:
    """Those of these terms (skeletons) written wholly in a script with no space between words (UNSPACED), of at
    least UNSPACED_TERM_CHARS characters: the ones found anywhere in a text, not only as a whole token."""
    return frozenset(term for term in terms
                     if len(term) >= UNSPACED_TERM_CHARS and all(UNSPACED.match(ch) for ch in term))


def text_hits(text: str, short_terms: frozenset, long_terms, *, parts=frozenset(), part_words=frozenset(),
              names_only=False, bare_parts_anywhere=True, whole_terms=frozenset()) -> bool:
    """Whether one text carries an Off-limits term: a long term anywhere in its separator-free form (which catches
    URLs and invisible punctuation), a short term or one of its short_variants as a whole token (a form also with
    its last vowel or y doubled), any of `parts` (the name parts, NAME_PART_TABLES) as a whole token,
    never inside a longer word, and the forms of `part_words` (the two- and three-letter name words,
    short_name_words; name_word_variants) the same way as a short term's, but never a two-letter word bare. Since
    v5, also a short term's inflected_forms (and a three-letter name word's) where written as a proper noun
    (proper_tokens), and since v6 its named_forms wherever written capitalised. Any text carrying a Unicode tag
    character withholds outright (v6): tags are invisible, and a name can be spelled in them alone. Since v7 every one
    of the text's _readings is matched this way. Since v8 also v8_forms (as a proper noun, capitalised or in lower
    case, as each says) and the long-name forms of `parts` (_v8_long, as a proper noun); with `names_only` (a column
    that holds names, NAMES_ONLY_COLUMNS) every form withholds whatever its case or place. Without
    `bare_parts_anywhere` (v8, every kind but a journal row) a bare part withholds where it is written capitalised,
    or in a names-only column: a part that is also an ordinary word ("young", "rose") written in lower case is that
    word there, while every form of a part still withholds as it does in a journal row.
    `whole_terms` are identifiers that match only as themselves (a handle or a username of letters only, review
    R2-M3): each withholds where it is a whole token of the text, whatever its length, and takes no form."""
    if TAG_CHARACTERS.search(text):
        return True
    return any(_reading_hits(reading, short_terms, long_terms, parts, part_words, names_only, bare_parts_anywhere,
                             whole_terms)
               for reading in _readings(text))


def _reading_hits(text: str, short_terms: frozenset, long_terms, parts, part_words, names_only=False,
                  bare_parts_anywhere=True, whole_terms=frozenset()) -> bool:
    plain = normalized(text)
    if long_terms:
        compact = "".join(ch for ch in plain if ch.isalnum())
        if any(term in compact for term in long_terms):
            return True
    if not short_terms and not parts and not part_words and not whole_terms:
        return False
    # A short name, or an identifier that matches only as itself, written wholly in a script with no space between
    # words: anywhere in a run of the text (UNSPACED). In `plain`, not the separator-free form: a space or a
    # comma between two characters is not the name.
    # BL-126: so is a name PART written wholly in such a script ("田中" of "田中 太郎" in "田中さんと会議"), which has no
    # capital to be read by, whatever the kind.
    in_a_run = unspaced_terms(frozenset(short_terms) | frozenset(whole_terms) | frozenset(parts))
    if in_a_run and any(term in plain for term in in_a_run):
        return True
    tokens = tokens_of(plain)
    if not short_terms.isdisjoint(tokens) or (whole_terms and not whole_terms.isdisjoint(tokens)):
        return True
    if whole_terms and run_together_hits(plain, frozenset(whole_terms)):
        return True
    if not short_terms and not parts and not part_words:
        return False
    bare = parts & tokens
    if bare and (bare_parts_anywhere or names_only or not bare.isdisjoint(_capital_tokens(text)[1])):
        return True
    variants = _variants(frozenset(short_terms))
    if part_words:
        variants = variants | _word_variants(frozenset(part_words))
    if not variants.isdisjoint(tokens) or any(
            token[-1] == token[-2] and token[-1] in _DOUBLED_ENDINGS and token[:-1] in variants
            for token in tokens if len(token) > 3):
        return True
    # A two-letter name word takes no inflected forms: it is never matched bare, and its forms are place names and
    # articles ("Las", "Des", "Das").
    terms = frozenset(short_terms) | frozenset(word for word in part_words if len(word) == 3)
    inflections, named = _inflections(terms) | _short_named(terms), _named(terms)
    proper8, named8, lower8, genitive = _v8_short(terms)
    long_forms, long_stems, soft = _v8_long(frozenset(parts)) if parts else (frozenset(), (), frozenset())
    inflections, named = inflections | proper8 | soft, named | named8
    long_tokens = _long_tokens(tokens, long_forms, long_stems)
    if parts:
        genitive = (genitive[0], genitive[1], genitive[2] | long_possessives(frozenset(parts)), genitive[3])
    genitives = frozenset().union(*genitive)
    # v10 (BL-172): forms withheld where written titled (a short word's), as a proper noun (a long part's) or with a
    # lower-case prefix before a capital (an Irish eclipsis; in any case in a names-only column), each read on the
    # tokens before the place is.
    titled10, any10 = _v10_short(terms)
    long10, long_any10 = _v10_long(frozenset(parts)) if parts else (frozenset(), frozenset())
    eclipsed = any10 | long_any10
    if not eclipsed.isdisjoint(tokens) and (names_only or not eclipsed.isdisjoint(v10_eclipsed_tokens(text))):
        return True
    if (inflections.isdisjoint(tokens) and named.isdisjoint(tokens) and lower8.isdisjoint(tokens) and not long_tokens
            and genitives.isdisjoint(tokens) and titled10.isdisjoint(tokens) and long10.isdisjoint(tokens)):
        return False
    if names_only:
        return True
    proper, capitalised, lower = _capital_tokens(text)
    if (not inflections.isdisjoint(proper) or not named.isdisjoint(capitalised) or not lower8.isdisjoint(lower)
            or not long_tokens.isdisjoint(proper) or not long10.isdisjoint(proper)):
        return True
    if not titled10.isdisjoint(tokens) and not titled10.isdisjoint(v10_titled_tokens(text)):
        return True
    return not genitives.isdisjoint(tokens) and _genitive_hits(text, genitive)


def tokens_of(plain: str) -> set:
    """The whole tokens of one normalized text that a short term (or one of its forms) must equal."""
    tokens = {skeleton(token) for token in _SEPARATORS.split(plain)}
    tokens.update(skeleton(token) for token in WORDS.findall(plain))
    # Added readings only, so no earlier match is lost: an apostrophe letter splits a word, and a letter repeated
    # three or more times reads once and twice ("Sammyyy" is "Sammy", "Saaam" is "Sam").
    tokens.update(skeleton(token) for token in _WORD_WITHOUT_APOSTROPHE.findall(plain))
    stretched = [token for token in tokens if _STRETCHED.search(token)]
    tokens.update(_STRETCHED.sub(r"\1", token) for token in stretched)
    tokens.update(_STRETCHED.sub(r"\1\1", token) for token in stretched)
    return tokens


def _strings(value, depth=0, keys=True):
    """Every string of a decoded JSON value. With `keys` (the default) the keys of its objects too; without, its
    values only, which is all an identifier is ever looked for in."""
    if depth > MAX_DEPTH:
        raise PolicyError(UNAVAILABLE)
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for key, child in value.items()
                for text in [*([str(key)] if keys else []), *_strings(child, depth + 1, keys)]]
    if isinstance(value, list):
        return [text for child in value for text in _strings(child, depth + 1, keys)]
    if value is None or type(value) in (int, float, bool):
        return []
    raise PolicyError(UNAVAILABLE)


def _decode(value):
    from .evidence import _json
    try:
        # JSON scalar cells are unsupported: registered metadata and inventories
        # are objects/arrays. Duplicate keys and nonfinite values also refuse.
        return _json(value, (dict, list))
    except PolicyError:
        raise PolicyError(UNAVAILABLE) from None


#: Columns a loaded row carries for the provenance lane (reconciliation_provenance.py), never text: no surface is read
#: from them (`keyed_surfaces`), so `observe` never reads them, and its remembered answer is keyed without them.
UNREAD_PREFIX = "_p2b_"


def keyed_surfaces(row: dict, *, keys=True) -> list[tuple]:
    """(column, texts) for every text surface of one row, in column order (v8: so a names-only column is known).
    Without `keys`, the keys inside a JSON column are left out (`_strings`)."""
    result, size = [], 0
    for key, value in row.items():
        if key.startswith(UNREAD_PREFIX):
            continue
        if value is None:
            continue
        if isinstance(value, bytes):
            # Unsupported valued binary content cannot be silently skipped.
            raise PolicyError(UNAVAILABLE)
        if isinstance(value, str):
            size += len(value.encode("utf-8"))
            if size > MAX_SURFACE_BYTES:
                raise PolicyError(UNAVAILABLE)
            result.append((key, _strings(_decode(value), keys=keys) if key.endswith("_json") and value else [value]))
        elif type(value) not in (int, float, bool):
            raise PolicyError(UNAVAILABLE)
    return result


def surfaces(row: dict) -> list[str]:
    return [text for _key, texts in keyed_surfaces(row) for text in texts]


def _item_values(value, key="", depth=0):
    """(key it is held under, text) for every string VALUE of one item of an answer, at any depth; no key is ever
    yielded as text. A value in a list is held under the list's key. Bytes, and nesting past MAX_DEPTH, refuse."""
    if depth > MAX_DEPTH or isinstance(value, bytes):
        raise PolicyError(UNAVAILABLE)
    if isinstance(value, str):
        if value:
            yield key, value
    elif isinstance(value, dict):
        for name, child in value.items():
            yield from _item_values(child, str(name), depth + 1)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for child in value:
            yield from _item_values(child, key, depth + 1)
    elif value is not None and not isinstance(value, (bool, int, float)):
        yield key, str(value)                 # a date, a decimal: read as it would be written out


def _item_keys(value, depth=0):
    """Every key of one item of an answer, at any depth, as text. Nesting past MAX_DEPTH refuses."""
    if depth > MAX_DEPTH:
        raise PolicyError(UNAVAILABLE)
    if isinstance(value, dict):
        for name, child in value.items():
            if str(name):
                yield str(name)
            yield from _item_keys(child, depth + 1)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for child in value:
            yield from _item_keys(child, depth + 1)


def _is_json_column(text: str) -> bool:
    """Whether a value held under a `_json` key is what `keyed_surfaces` reads as a JSON column: an object or an
    array this module can decode. Anything else under such a key is read as plain text, keys and all."""
    try:
        _decode(text)
    except PolicyError:
        return False
    return True


def rows_revision(groups):
    # Bounded native groups, streamed so a populated entity spine is not
    # accidentally capped by the signed-request grammar's 1 MiB limit.
    return digest_stream({"version": VERSION, "groups": Rows(
        [index, len(group), *sorted(digest({key: repr(value) for key, value in row.items()}) for row in group)]
        for index, group in enumerate(groups))})


def context_bookkeeping(table: str) -> frozenset:
    """The columns of `table` the context revision leaves out (CONTEXT_REVISION_CONTRACT): the store's
    bookkeeping timestamps on a conversation and its roster, and for the other context tables the columns the
    owner's review surface already leaves out (`evidence.REVIEW_SURFACE_EXCLUSIONS`: batch ids, ingest and row
    timestamps, the disclosure sweep's columns). The veto never uses this: it reads every column."""
    from .evidence import REVIEW_SURFACE_EXCLUSIONS
    return CONTEXT_BOOKKEEPING.get(table, frozenset()) | REVIEW_SURFACE_EXCLUSIONS.get(table, frozenset())


def _revision_rows(table: str, rows: list) -> list:
    """`rows` without `table`'s bookkeeping columns, for the context revision only."""
    excluded = context_bookkeeping(table)
    return [{key: value for key, value in row.items() if key not in excluded} for row in rows]


def _spelled(values) -> list:
    """Every spelling of each name (name_spellings), in order."""
    return [spelling for value in values for spelling in name_spellings(value)]


def _handle_keys(value) -> set:
    """The keys a handle is matched by: its skeleton and, for a phone number, its last ten digits. Empty when the
    value names nothing (the closure's own reading of a reached contact's handle withholds on that)."""
    if not isinstance(value, str) or not value.strip():
        return set()
    key = skeleton(value)
    if not key:
        return set()
    keys = {key}
    plain = normalized(value)
    digits = "".join(ch for ch in plain if ch.isdecimal())
    if len(digits) >= 10 and all(ch.isdecimal() or ch in "+-(). " for ch in plain):
        keys.add(digits[-10:])
    return keys


def matches_only_as_itself(value) -> bool:
    """Whether an identifier (a handle, a username, a contact id, an address, a number) is one that must stand as a
    whole token to match: it has no digit and no "@". One with a digit or an "@" keeps the reading it always had,
    anywhere in the text with separators read through, which is what finds a number written with spaces or an
    address inside a link. A bare word is different: the handle "work" was found in "network" and in "slow or",
    "king" in every "-king", and on four invented homes one such handle withheld 83 of 820 of the owner's messages
    and 42 of 150 journal entries from every share (the owner's decision of 7 Oct 2026; review R2-M3)."""
    return isinstance(value, str) and "@" not in value and not any(ch.isdecimal() for ch in normalized(value))


#: NR166B: whether `EntityBoundary.one_pass` remembers anything. Only the equivalence proofs and the tests turn it off,
#: to compare a pass with the memory against the same pass without it; it is not a switch of the node's.
PASS_MEMORY = True
#: The value types an observed row may hold for its answer to be remembered (`_observed_key`). Anything else (bytes, a
#: nested value, a subclass of these) is simply not remembered: that call runs in full, as it did before NR166B.
_KEY_TYPES = (str, int, float, bool, type(None))


def _observed_key(table, record_id, source_id, dataset_id, row) -> bytes | None:
    """The key `observe`'s answer is remembered under: SHA-256 of an injective encoding of the item's identity and of
    the row's every (column, type, value), in the row's own column order, except the UNREAD_PREFIX columns. None when
    the row cannot be encoded so (not a plain dict, a value of another type, a float that is not finite): then nothing
    is looked up or kept.

    Why the UNREAD_PREFIX columns may be left out: `_observe` reads its row in exactly these places, and none of them
    reads such a column: `_hits` through `keyed_surfaces`, which passes over them before looking at the value, and
    `row.get` of "conversation_id", "reply_to_message_id" and "payload_json" (`_observe`, `_context`, `_reply_context`).
    A member's dependency row (`resolver._load`) carries them and its live row does not; the two are one answer.

    Injective: each value is written with its exact type's name beside it, as JSON (a string's escaping and a float's
    shortest repr both round-trip), so two rows have one key only if they have the same columns, in the same order,
    with values of the same types that are equal. Order is in the key because `_hits` stops at the first surface
    that matches, so two orders of one row could differ in whether a later column's fault is reached."""
    if type(row) is not dict:
        return None
    identity = [table, record_id, source_id, dataset_id]
    if any(type(value) not in _KEY_TYPES for value in identity):
        return None
    cells = []
    for column, value in row.items():
        if type(column) is not str:
            return None
        if column.startswith(UNREAD_PREFIX):   # never read by `_observe` (UNREAD_PREFIX), so never in the key
            continue
        if type(value) not in _KEY_TYPES:
            return None
        cells.append([column, type(value).__name__, value])
    try:
        encoded = json.dumps([[type(value).__name__ for value in identity], identity, cells],
                             ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8", "surrogatepass")).digest()
    except (TypeError, ValueError, UnicodeError, RecursionError, OverflowError):
        return None


class _Pass:
    """What one boundary remembers for the length of one `one_pass` scope, on the thread that opened it. Its
    entries are booleans and digests (never a text). `close()` empties it; a closed pass is never read again."""

    __slots__ = ("thread", "open", "observed", "texts", "changes")

    def __init__(self, changes=None):
        self.thread = threading.get_ident()
        self.open = True
        # The connection's `total_changes` when the scope opened: once it moves, the connection has written, and a
        # rollback could put back what an entry was made on without moving any part of the token, so nothing is
        # served or kept for the rest of the scope (review of NR166B, finding 1).
        self.changes = changes
        self.observed = {}   # _observed_key -> (snapshot token, (matched, revision))
        self.texts = {}      # (reading, SHA-256 of a text) -> its text_hits answer (`EntityBoundary._text_hits`)

    def usable(self) -> bool:
        return self.open and self.thread == threading.get_ident()

    def close(self) -> None:
        self.open = False
        self.observed.clear()
        self.texts.clear()


def _select(conn, table, required, where, args, limit, projected, optional=frozenset()) -> tuple:
    """What `EntityBoundary._table` reads, with its checks: (the catalog rows, `PRAGMA table_info`, the selected
    column names, the rows), each row a plain tuple. A table that is missing, not a table, short of a required column
    or over `limit` rows refuses, as it always has. An `optional` column is selected too where the table has it, and
    left out where it does not (DR-82: `entity_type`, which some tables of entities never had)."""
    schema = [tuple(row) for row in conn.execute("SELECT type FROM sqlite_master WHERE name=?", (table,)).fetchmany(2)]
    columns = [tuple(row) for row in conn.execute(f"PRAGMA table_info({table})")]
    if len(schema) != 1 or schema[0][0] != "table" or not required <= {row[1] for row in columns}:
        raise PolicyError(UNAVAILABLE)
    fields = ",".join(sorted(set(required) | (set(optional) & {row[1] for row in columns}))) if projected else "*"
    cursor = conn.execute(f"SELECT {fields} FROM {table} {where}", args)
    names = [column[0] for column in cursor.description]
    rows = cursor.fetchmany(limit + 1)
    if len(rows) > limit:
        raise PolicyError(UNAVAILABLE)
    return schema, columns, names, [tuple(row) for row in rows]


def _fingerprint(seen) -> bytes | None:
    """NR186: SHA-256 of what one `_select` returned, under an injective encoding: the catalog rows, the table's
    columns, the names and the row count, then each row's `repr` on its own line. A row is a tuple of the values
    SQLite hands Python (str, int, float, bytes, None), whose `repr` is a literal that reads back as exactly that
    tuple (types included: 1, 1.0, '1' and b'1' differ) and never holds a raw newline, so the lines are the rows.
    Never raises: a read whose fingerprint cannot be made is None, which `unchanged_on` never takes as unchanged."""
    try:
        schema, columns, names, rows = seen
        found = hashlib.sha256(repr((schema, columns, names, len(rows))).encode("utf-8", "surrogatepass"))
        found.update(("\n" + "\n".join(map(repr, rows))).encode("utf-8", "surrogatepass"))
        return found.digest()
    except Exception:  # noqa: BLE001 -- no fingerprint: the pass builds afresh at every read
        return None


def unchanged_on(conn, reads) -> bool:
    """NR186: whether every read a recorded construction made (`EntityBoundary(..., record=True)`, its `_reads`)
    returns exactly what it returned then, read again now on `conn`'s snapshot.

    Then `EntityBoundary(conn)` would be that boundary: construction is a function of what its `_table` reads return
    (in order; a later read's arguments, the closure's mention batches, come from earlier answers) and of this
    module's fixed tables, so equal answers make equal closures, terms, groups, mentions and revision. Construction
    reads the connection only through `_table` (tests/permissions_v2/test_nr186_review_pass_boundary.py traces it).
    Anything that cannot be read, or a read with no fingerprint, is False: the caller builds afresh."""
    if not reads:
        return False
    for (table, required, where, args, limit, projected, optional), fingerprint in reads:
        if fingerprint is None:
            return False
        try:
            seen = _select(conn, table, required, where, args, limit, projected, optional)
        except Exception:  # noqa: BLE001 -- unreadable, or refused as construction would: not unchanged
            return False
        if _fingerprint(seen) != fingerprint:
            return False
    return True


#: How the owner's entity card names the first way the share closure reaches an entity (`EntityBoundary.explain`): on
#: the list; linked to something Off-limits (a merge record, or one of its own bound names); or a whole name it shares
#: with something Off-limits. (The closure reaches an entity only by an id or a name: a contact queues no entity.)
LISTED, MERGED, ALIAS, SAME_NAME = "listed", "merged", "alias", "same_name"
#: Steps `explain` walks back towards the entry before it stops (a chain is a few steps; this only bounds a cycle).
EXPLAIN_MAX_STEPS = 64


class _Trace:
    """What `EntityBoundary(explain=True)` records while it closes: the owner's entity card only (DR-18).

    `reached[node]` is the queued value `(kind, value)` that first reached an entity row (`("entity", index)`: the
    live rows, then the merge tombstones) or a contact (`("contact", index)`). `origin[(kind, value)]` is where that
    value was read: an entry (`("entry", i)`), a reached entity or contact, a reached contact's id (its handles:
    `("contact_id", id)`) or a mention of a reached id (`("mention", entity_id)`). The queue is first in, first out,
    so the first way recorded is a shortest one. No decision of the boundary reads any of this."""

    def __init__(self):
        self.flags, self.reached, self.origin = [], {}, {}
        self.rows, self.live, self.contacts, self.by_id, self.by_contact = [], 0, [], {}, {}

    def entry(self, flag, terms) -> None:
        """One Off-limits entry: its entity id and the terms its own names gave (`EntityBoundary._names`)."""
        here = ("entry", len(self.flags))
        self.flags.append(flag)
        if flag.get("entity_id"):
            self.origin.setdefault(("id", flag["entity_id"]), here)
        for term in terms:
            self.origin.setdefault(("term", term), here)

    def bind(self, rows, live, contacts, by_id, by_contact) -> None:
        self.rows, self.live, self.contacts, self.by_id, self.by_contact = rows, live, contacts, by_id, by_contact

    def _reached_row(self, kind, key, index):
        """The first reached row of this kind under this key (`by_id` for entities, `by_contact` for contacts)."""
        for found in index.get(key, ()):
            if (kind, found) in self.reached:
                return (kind, found)
        return None

    def source(self, item):
        """Where a queued value was read, as a node or an entry: `(node, how)`, `how` being "name", "mention" (a
        spelling seen in a reached entity's records) or "handle" (a reached contact's handle); None if unknown."""
        origin, how = self.origin.get(item), "name"
        for _ in range(EXPLAIN_MAX_STEPS):
            if origin is None or origin[0] in ("entry", "entity", "contact"):
                return (origin, how) if origin is not None else None
            if origin[0] == "contact_id":
                how = "handle"
                found = self._reached_row("contact", origin[1], self.by_contact)
                if found:
                    return (found, how)
                origin = self.origin.get(("contact", origin[1]))
            else:  # a mention of a reached id
                how = "mention"
                found = self._reached_row("entity", origin[1], self.by_id)
                if found:
                    return (found, how)
                origin = self.origin.get(("id", origin[1]))
        return None


class EntityBoundary:
    """One canonical SQLite read transaction; never retained between reads, except where `rebind` says (a search's
    stages; NR186's review pass, `review_pass_boundary`), and then only as a copy rebound to the next read.

    `waiting` (default True) is whether the boundary reads what the upgrade carried and the owner has not acted on
    (CARRIED_WAITING). Everything a share's release reads builds the boundary with the default: a carried person is
    withheld from every share at once. The one caller that passes False is the legacy read-time guard when it
    filters rows for the owner's own client (`BlackholeGuard.filter_observed_canonical_rows`), which must read as
    it did before the upgrade; no share door, review or index is built that way.

    ONLY_WAITING (the fourth round) is the other half: the boundary over nothing but the entries that are carried
    and waiting as a whole. It exists so the routine lane can apply such an entry to one item at a time with this
    module's own matcher (`blackhole_guard.CarriedItems`); it releases nothing, and no share is built that way.

    `record` (NR186, only `review_pass_boundary` passes it) also keeps, in `_reads`, a fingerprint of every read the
    construction makes, for `unchanged_on`; it changes nothing the boundary reads or decides."""

    def __init__(self, conn, *, waiting=True, record=False, explain=False):
        self.conn = conn
        # NR186: with `record`, (the call, a fingerprint of what it returned) for each `_table` read this construction
        # makes, in order; the caller takes it once construction ends. None otherwise.
        self._reads = [] if record else None
        # The owner's entity card (`explain`, `effective_off_limits`): how this closure first reached each entity and
        # contact. None for every share door: nothing is recorded and nothing the boundary reads or decides changes.
        self._trace = _Trace() if explain else None
        self.ids, self.contacts, self.terms, self.handles = set(), set(), set(), set()
        # Which terms are names (of an entry, an entity, a contact, a learned mention), which are identifiers (a
        # handle, a username, an id), and which identifiers match only as themselves (`matches_only_as_itself`).
        # A term that is anybody's name is read as a name whatever else lists it: `_term_groups`.
        self.name_terms, self.identifier_terms, self.whole_identifiers = set(), set(), set()
        self._groups = (frozenset(), frozenset(), frozenset())
        # Match-only vocabulary for NAME_PART_TABLES; never a closure key (a shared first name links no one).
        self.name_parts = set()
        # Its two- and three-letter name words, which also withhold through their pet-name forms (short_name_words).
        self.name_short_words = set()
        # v11: the parts and short words of the names that are ONE word (one_word_name): all a journal row reads.
        self.whole_name_parts, self.whole_short_words = set(), set()
        self._context_cache = {}
        # NR166B: what the current `one_pass` scope remembers (a `_Pass`), None outside one.
        self._pass = None
        # NR175: the forms of this boundary's term sets, made current while it matches (`_forms_scope`).
        self._forms = {}
        # What the item rule has looked up (`carries_a_reached_id`): an id's verdict, and a table never made.
        self._reached_ids, self._absent_tables = {}, {}
        try:
            flags = self._table("entity_blackholes", {"entity_id", "normalized_name", "canonical_name", "aliases_json"})
            if waiting == ONLY_WAITING:
                flags = [flag for flag in flags if self._waits_whole(flag)]
            elif not waiting:
                flags = self._without_waiting(flags)
            self.active = bool(flags)
            if not self.active:
                self.revision = digest({"version": VERSION, "active": False})
                return
            # DR-82: the kind decides whether a name withholds word by word. Optional: a table of entities without
            # the column is read as before, every entity a person.
            entities = self._table("entities", {"entity_id", "canonical_name", "normalized_name", "aliases_json", "identifiers_json", "contact_id"}, projected=True,
                                   optional={"entity_type"})
            self._entity_types = {row["entity_id"]: row.get("entity_type") for row in entities if row.get("entity_id")}
            merges = self._table("entity_merge_tombstones", {"absorbed_entity_id", "merged_into", "canonical_name", "aliases_json", "identifiers_json"})
            contacts = self._table("contacts", {"contact_id", "display_name"})
            identifiers = self._table("contact_identifiers", {"contact_id", "identifier", "identifier_type"})
            for flag in flags:
                if not skeleton(flag["normalized_name"]) or not isinstance(flag["entity_id"], str):
                    raise PolicyError(UNAVAILABLE)
                terms_before = set(self.terms) if self._trace is not None else None
                if flag["entity_id"]:
                    self.ids.add(flag["entity_id"])
                self._names(flag)
                if self._trace is not None:
                    self._trace.entry(flag, self.terms - terms_before)
            self._close_identities(entities, merges, contacts, identifiers)
            self._mentions_by_record = {}
            for mention in self.mentions:
                self._mentions_by_record.setdefault(mention["record_id"], []).append(mention)
            self.terms.discard("")
            self.name_terms.discard("")
            self._groups = self._term_groups()
            # Recompute the closure against the full current universe, but bind
            # only the protection decisions it produces. Unrelated enrichment
            # must not invalidate every grant. New protected aliases, reminted
            # IDs, merges, contact links and mentions still change this digest.
            self.revision = digest({"version": VERSION, "revision_contract": "protected-closure/v4",
                "ids": sorted(self.ids), "contacts": sorted(self.contacts),
                "terms": sorted(self.terms), "handles": sorted(self.handles),
                "name_parts": sorted(self.name_parts),
                # Two spellings with one skeleton and the same parts can differ in their two-letter words.
                "name_short_words": sorted(self.name_short_words),
                # Only where some term is an identifier and nobody's name (a carried contact's handles): there the
                # reading differs from the one this revision named before. Every other boundary keeps its revision.
                **({"identifiers": sorted(self._groups[1] | self._groups[2]),
                    "whole_identifiers": sorted(self._groups[2])} if (self._groups[1] or self._groups[2]) else {}),
                # Only where some term is one the fourth round reads anywhere in a run (UNSPACED): there an index
                # built at the revision before may hold a record this one withholds. Every other boundary keeps
                # its revision.
                **({"unspaced_terms": sorted(self._in_a_run())} if self._in_a_run() else {}),
                "mentions": rows_revision([self.mentions])})
        except (sqlite3.Error, TypeError, ValueError, RecursionError):
            raise PolicyError(UNAVAILABLE) from None

    def rebind(self, conn):
        """This closure over another read transaction of the SAME rows, with no per-record read made yet.

        Only for a caller that has proven a closure built on `conn` would be this one: either no commit landed
        between the snapshot this closure was built on and `conn`'s (search_index.SearchVerification), or every
        read its construction made returns the same on `conn` (NR186, `unchanged_on`). The protected closure and
        its revision are shared; nothing mutates them after construction. The context cache starts
        empty, so every conversation, roster and reply read runs again on `conn`.
        """
        other = copy.copy(self)
        other.conn = conn
        other._context_cache = {}
        other._reached_ids, other._absent_tables = {}, {}
        other._pass = None   # NR166B: a pass is this object's and this connection's; the copy starts outside one
        other._reads = None  # NR186: the copy records nothing (its per-record reads are never a construction's)
        # NR175: the copy keeps `_forms` (copy.copy shares it): they are forms of the closure's own term sets, which
        # the copy shares too, and they read no row and no connection.
        return other

    @contextlib.contextmanager
    def _forms_scope(self):
        """NR175: this boundary's forms memory (`_per_boundary`) is current on this context inside, and the variable is
        reset on every way out (a return, a refusal, an exception). A boundary made without `__init__` has none."""
        token = _BOUNDARY_FORMS.set(getattr(self, "_forms", None))
        try:
            yield
        finally:
            _BOUNDARY_FORMS.reset(token)

    @contextlib.contextmanager
    def one_pass(self):
        """NR166B: inside, `observe` answers a row it has already answered in this scope from memory, on this thread,
        and `_hits` a text it has already matched under the same reading (cache 2: `_text_hits`, which says why).

        For a caller that matches the same rows several times over one read: a share index's member loop
        (search_index.py `_current`). Not the build: `_rebuild_once` is pinned by the grant census, which mirrors it. What is kept is `observe`'s answer, a boolean and a digest, keyed
        by `_observed_key` (the item's identity and the row's exact content) and stamped with the connection's
        snapshot token (`_snapshot_token`). An entry is served only when the key and the token are equal again, so:
          - a changed row (any column, its type, the column order) has another key and is matched in full;
          - a changed database is another token: `PRAGMA data_version` moves when any other connection's commit
            becomes visible to this one (it is fixed inside a read transaction, so a commit landing during the
            caller's read moves nothing, as nothing is visible), and `total_changes` moves when this connection
            writes; outside a transaction there is no token and nothing is remembered;
          - a changed Off-limits list or vocabulary is another boundary: the closure is fixed when the boundary is
            built and the memory is this object's own (`rebind` starts its copy outside any pass);
          - a refusal is never kept: an `observe` that raises stores nothing, and the next call reads again.
        The memory is emptied when the scope ends, on every path (a return, a refusal, an exception). A scope opened
        while one is open (on this thread or another) remembers nothing of its own and leaves the outer one to clear.
        Another thread inside the scope reads in full. Nothing here outlives the `with` block.

        Cache 3: the scope also sets `_PASS_NORMALIZER`, under which `normalized` and `skeleton` remember their answer
        per exact string (`_Normalizer`, which holds text and says how it is bounded); it is closed and emptied, and
        the variable reset, in the same `finally`."""
        if not PASS_MEMORY or self._pass is not None:
            yield self
            return
        memory = self._pass = _Pass(getattr(self.conn, "total_changes", None))
        # Cache 3: the normalisers' memory, unless a scope of this thread already holds one (it then ends it).
        normalizer = token = None
        current = _PASS_NORMALIZER.get()
        if current is None or not current.usable():
            normalizer = _Normalizer()
            token = _PASS_NORMALIZER.set(normalizer)
        try:
            yield self
        finally:
            self._pass = None
            memory.close()
            if normalizer is not None:
                normalizer.close()
                try:
                    _PASS_NORMALIZER.reset(token)
                except ValueError:   # left in another context than it was entered in: none is left set here
                    _PASS_NORMALIZER.set(None)

    def _snapshot_token(self):
        """(data_version, total_changes) of this boundary's connection inside a transaction and inside a scope whose
        connection has not written since it opened, else None (never equal)."""
        try:
            if not self.conn.in_transaction:
                return None
            memory = self._pass
            if memory is None or memory.changes is None or memory.changes != self.conn.total_changes:
                # The connection wrote since the scope opened (a write a rollback can undo leaves the token as it
                # was): no token, so the full path runs for the rest of the scope.
                return None
            return (self.conn.execute("PRAGMA data_version").fetchone()[0], self.conn.total_changes)
        except (sqlite3.Error, AttributeError, TypeError, IndexError):
            return None

    def _close_identities(self, entities, merges, contacts, identifiers):
        """Visit each recorded association once, including learned mention aliases.

        Repeated whole-universe scans made a reverse-ordered merge chain take
        quadratic work. Queued ids/names retain the same conservative closure;
        newly learned mention spellings also close reminted entities/contacts.
        """
        by_id, by_name, by_contact, handles = (defaultdict(list) for _ in range(4))
        entity_rows = [*entities, *merges]
        entity_names = []
        for index, row in enumerate(entity_rows):
            names = set(filter(None, map(skeleton, _spelled(self._name_values(row)))))
            entity_names.append(names)
            for key in ("entity_id", "absorbed_entity_id", "merged_into"):
                if row.get(key):
                    by_id[row[key]].append(index)
            for name in names:
                by_name[name].append(index)
        for row in identifiers:
            handles[row["contact_id"]].append(row["identifier"])
        # v8: a contact is reached by a protected term equal to its display name (as before), to one of its handles,
        # or to its id, so an Off-limits name that is a phone number, an email or a contact's id protects that contact
        # (the upgrade step that carries the older per-person "exclude" choices writes such names).
        contact_names = defaultdict(list)
        for index, row in enumerate(contacts):
            by_contact[row["contact_id"]].append(index)
            for spelling in name_spellings(row["display_name"] or ""):
                contact_names[skeleton(spelling)].append(index)
            if isinstance(row["contact_id"], str) and skeleton(row["contact_id"]):
                contact_names[skeleton(row["contact_id"])].append(index)
            for handle in handles.get(row["contact_id"], ()):
                for key in _handle_keys(handle):
                    contact_names[key].append(index)
        contact_names.pop("", None)
        sets = {"id": self.ids, "term": self.terms, "contact": self.contacts}
        queue = deque((kind, value) for kind, values in sets.items() for value in values)
        # The owner's card only (`_Trace`): the row each value `add` queues was read from. Never read by a decision.
        trace = self._trace
        if trace is not None:
            trace.bind(entity_rows, len(entities), contacts, by_id, by_contact)
        parent = None

        def add(kind, values, name=False):
            for value in values:
                if name and value:
                    self.name_terms.add(value)
                if value and value not in sets[kind]:
                    sets[kind].add(value)
                    queue.append((kind, value))
                    if trace is not None:
                        trace.origin.setdefault((kind, value), parent)

        seen_entities, seen_contacts, queried_ids = set(), set(), set()
        self.mentions = []
        mention_columns = {"entity_id", "record_id", "source_id", "canonical_table", "surface_text"}
        self._table("entity_mentions", mention_columns, where="WHERE 0")
        while True:
            while queue:
                kind, value = queue.popleft()
                linked_entities = by_id[value] if kind == "id" else by_name[value] if kind == "term" else ()
                for index in linked_entities:
                    if index in seen_entities:
                        continue
                    seen_entities.add(index)
                    parent = ("entity", index)
                    if trace is not None:
                        trace.reached.setdefault(parent, (kind, value))
                    row = entity_rows[index]
                    add("id", (row.get(key) for key in ("entity_id", "absorbed_entity_id", "merged_into")))
                    add("term", entity_names[index], name=True)
                    # Parts only for the entities the closure reaches, not the whole universe.
                    name_values = _spelled(self._name_values(row))
                    # DR-82: a person's names word by word; any other kind's only where a name is one word.
                    self.name_parts.update(*map(name_parts, worded(name_values, row.get("entity_type"))))
                    self.name_short_words.update(*map(short_name_words, worded(name_values, row.get("entity_type"))))
                    self._collect_whole(name_values)
                    add("contact", [row.get("contact_id")])
                    if row.get("identifiers_json"):
                        values = _decode(row["identifiers_json"])
                        if not isinstance(values, list) or any(not isinstance(handle, str) for handle in values):
                            raise PolicyError(UNAVAILABLE)
                        for handle in values:
                            add("term", self._handle(handle))
                linked_contacts = by_contact[value] if kind == "contact" else contact_names[value] if kind == "term" else ()
                for index in linked_contacts:
                    if index in seen_contacts:
                        continue
                    seen_contacts.add(index)
                    parent = ("contact", index)
                    if trace is not None:
                        trace.reached.setdefault(parent, (kind, value))
                    row = contacts[index]
                    add("contact", [row["contact_id"]])
                    display = _spelled([row["display_name"] or ""])
                    add("term", map(skeleton, display), name=True)
                    self.name_parts.update(*map(name_parts, display))
                    self.name_short_words.update(*map(short_name_words, display))
                    self._collect_whole(display)
                    if row.get("known_usernames_json"):
                        names = _decode(row["known_usernames_json"])
                        if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
                            raise PolicyError(UNAVAILABLE)
                        for username in names:
                            add("term", self._identifier(username, map(skeleton, name_spellings(username))))
                if kind == "contact":
                    parent = ("contact_id", value)
                    for handle in handles[value]:
                        # A reached contact's handle that holds no letter and no digit ("._.", a dash, an emoji)
                        # can match no text and reach nobody, so it is passed over. It used to refuse the whole
                        # boundary: one such handle on one excluded contact, and after the upgrade step every
                        # share on the node refused every read (review R2-H2). This one case only: every other
                        # value the closure cannot read still withholds everything.
                        if isinstance(handle, str) and not skeleton(handle):
                            continue
                        add("term", self._handle(handle))
            pending = sorted(self.ids - queried_ids)
            if not pending:
                break
            # Bounded batches work on SQLite builds with a 999-variable ceiling.
            for start in range(0, len(pending), 400):
                batch = pending[start:start + 400]
                marks = ",".join("?" for _ in batch)
                found = self._table("entity_mentions", mention_columns,
                    where=f"WHERE entity_id IN ({marks})", args=tuple(batch), limit=MAX_ROWS - len(self.mentions))
                self.mentions.extend(found)
                for mention in found:
                    if mention["surface_text"]:
                        parent = ("mention", mention["entity_id"])
                        add("term", map(skeleton, name_spellings(mention["surface_text"])), name=True)
            queried_ids.update(pending)

    def _table(self, table, required, *, where="", args=(), limit=MAX_ROWS, projected=False, optional=frozenset()):
        seen = _select(self.conn, table, required, where, args, limit, projected, optional)
        reads = getattr(self, "_reads", None)
        if reads is not None:
            # NR186: only a recording construction (`record`), and only a fingerprint (`unchanged_on`).
            reads.append(((table, frozenset(required), where, tuple(args), limit, projected, frozenset(optional)),
                          _fingerprint(seen)))
        _schema, _columns, names, rows = seen
        return [dict(zip(names, row)) for row in rows]

    @staticmethod
    def _name_values(row):
        names = [row[key] for key in ("normalized_name", "canonical_name") if row.get(key)]
        if row.get("aliases_json") is not None:
            aliases = _decode(row["aliases_json"])
            if not isinstance(aliases, list) or any(not isinstance(alias, str) for alias in aliases):
                raise PolicyError(UNAVAILABLE)
            names.extend(aliases)
        if any(not isinstance(name, str) for name in names):
            raise PolicyError(UNAVAILABLE)
        return names

    def _names(self, row):
        """One Off-limits entry's names: terms, name parts and short name words. A value the entry lists among its
        identifiers (IDENTIFIER_ALIASES: a carried contact's handles, usernames and id) is read as the closure reads
        a reached contact's own handles, whole (`_handle`), and gives no name part: the words of an id or of an
        address ("contact", "default", "mail") are nobody's name (review R1 node, R-M5). An entry without the list
        reads every value as a name, as before; a list that cannot be read withholds everything."""
        identifiers = self._identifier_keys(row)
        for value in self._name_values(row):
            spellings = name_spellings(value)
            if identifiers and skeleton(value) in identifiers:
                for spelling in spellings:
                    if _handle_keys(spelling):
                        self.terms.update(self._handle(spelling))
                continue
            named = set(filter(None, map(skeleton, spellings)))
            self.terms.update(named)
            self.name_terms.update(named)
            # DR-82: word by word for a person (or an entry whose entity is not known), whole otherwise.
            kind = getattr(self, "_entity_types", {}).get(row.get("entity_id"))
            self.name_parts.update(*map(name_parts, worded(spellings, kind)))
            self.name_short_words.update(*map(short_name_words, worded(spellings, kind)))
            self._collect_whole(spellings)

    def _collect_whole(self, values) -> None:
        """v11: the parts and short words of each of these names that is one word (one_word_name)."""
        for value in values:
            if value and one_word_name(value):
                self.whole_name_parts.update(name_parts(value))
                self.whole_short_words.update(short_name_words(value))

    @staticmethod
    def _waits_whole(flag) -> bool:
        """Whether this entry is carried and waiting as a whole (the mark's `whole`). A mark that cannot be read
        marks nothing: the entry is then a full entry, for this reading as for every other."""
        import json

        raw = flag.get(CARRIED_WAITING)
        if not raw:
            return False
        try:
            mark = json.loads(raw)
        except (TypeError, ValueError):
            return False
        return isinstance(mark, dict) and isinstance(mark.get("terms", []), list) and mark.get("whole") is True

    @staticmethod
    def _without_waiting(flags) -> list:
        """The entries as the owner's own client reads them: none that is carried and waiting, and a full entry
        without the names, identifiers and entity link the upgrade added to it. A mark that cannot be read marks
        nothing, so the entry is read whole."""
        import json

        kept = []
        for flag in flags:
            raw = flag.get(CARRIED_WAITING)
            if not raw:
                kept.append(flag)
                continue
            try:
                mark = json.loads(raw)
            except (TypeError, ValueError):
                mark = None
            if not isinstance(mark, dict) or not isinstance(mark.get("terms", []), list):
                kept.append(flag)
                continue
            if mark.get("whole") is True:
                continue
            gone = {skeleton(term) for term in mark.get("terms", []) if isinstance(term, str)}
            flag = dict(flag)
            aliases = _decode(flag["aliases_json"]) if flag.get("aliases_json") is not None else []
            if isinstance(aliases, list):
                flag["aliases_json"] = json.dumps([alias for alias in aliases
                                                   if not (isinstance(alias, str) and skeleton(alias) in gone)])
            if isinstance(mark.get("entity_id"), str) and mark["entity_id"] and mark["entity_id"] == flag.get("entity_id"):
                flag["entity_id"] = ""
            kept.append(flag)
        return kept

    @staticmethod
    def _identifier_keys(row) -> set:
        """The skeletons of the values one entry marks as identifiers, not names (IDENTIFIER_ALIASES)."""
        raw = row.get(IDENTIFIER_ALIASES)
        if raw is None:
            return set()
        values = _decode(raw)
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            raise PolicyError(UNAVAILABLE)
        return set(filter(None, map(skeleton, values)))

    def _handle(self, value):
        keys = _handle_keys(value)
        if not keys:
            raise PolicyError(UNAVAILABLE)
        self.handles.update(keys)
        self._identifier(value, keys)
        return keys

    def _identifier(self, value, keys):
        """Record these keys as an identifier's, and whether it matches only as itself. Returns the keys."""
        keys = set(filter(None, keys))
        self.identifier_terms.update(keys)
        if matches_only_as_itself(value):
            self.whole_identifiers.update(keys)
        return keys

    def _term_groups(self):
        """(names, identifiers read as always, identifiers that match only as themselves), disjoint and together
        `self.terms`. A term that is anybody's name is a name: nothing an identifier list says can make the
        boundary stop reading a real name as one."""
        identifiers = (self.identifier_terms & self.terms) - self.name_terms
        whole = frozenset(identifiers & self.whole_identifiers)
        return frozenset(self.terms - identifiers), frozenset(identifiers - whole), whole

    def _in_a_run(self) -> frozenset:
        """The terms of this boundary that are found anywhere in a run of text (`unspaced_terms`): its short names
        and its identifiers that match only as themselves, where written wholly in a script with no spaces."""
        names, _identifiers, whole_identifiers = self._groups
        with self._forms_scope():
            return unspaced_terms(split_terms(names)[0] | whole_identifiers)

    def _hits(self, row, name_parts=False, bare_parts_anywhere=True):
        """Whether any surface of the row carries a protected term; with `name_parts`, also a part of a protected
        name as a whole word and the forms of the parts (callers pass the flag positionally). Since v8 every check a
        share's release reads passes it (observe, legacy_veto, mentions_protected); without it this is the whole-term
        reading `name_part_match_only` compares against. A NAMES_ONLY_COLUMNS column reads every word as a name.
        Without `bare_parts_anywhere` a bare part withholds only where written capitalised (text_hits): every
        kind but NAME_PART_TABLES, whose rows kept the v3 rule.

        NR166B: inside `one_pass` each text's match is kept for the pass (`_text_hits`): a neighbour's text that up
        to four members are reviewed with, a member's own text read again as another's neighbour.

        NR175: the forms of this boundary's term sets are remembered on the boundary while it matches (`_hits_read`,
        under `_forms_scope`)."""
        with self._forms_scope():
            return self._hits_read(row, name_parts, bare_parts_anywhere)

    def _hits_read(self, row, name_parts, bare_parts_anywhere):
        """`_hits`, with this boundary's forms memory current."""
        surfaces_by_key = keyed_surfaces(row)
        # Short terms (initials, short names) match whole tokens and their pet-name forms only, never inside a
        # larger word ("M.E." in "message"); full names and handles match anywhere (text_hits). A name part is
        # matched as a whole word only, never inside a longer word: the same token sets the short terms use, under
        # the same normalisation (accents, invisible characters, confusables, punctuation), so a possessive or a
        # punctuated spelling of the part still counts.
        names, identifiers, whole_identifiers = self._groups
        short_terms, long_terms = split_terms(names)
        # v11 (owner ruling of 20 Nov 2026): a journal row, and every reading that cites the journal's rule (an
        # interest label, an inferred fact's value), withholds on a WHOLE protected name or alias only: in any case,
        # through every variation the whole-term reading reads (spacing, punctuation, invisible and look-alike
        # characters), and, for a name that is one word, through every form of it. One word of a longer name, bare
        # or in a form, is no match there. Every other kind reads all the parts, as since v8.
        whole_only = name_parts and bare_parts_anywhere
        parts = (self.whole_name_parts if whole_only else self.name_parts) if name_parts else frozenset()
        part_words = (self.whole_short_words if whole_only else self.name_short_words) if name_parts else frozenset()
        memory = self._pass if self._pass is not None and self._pass.usable() else None
        if any(self._text_hits(memory, ("name", bool(name_parts), bool(bare_parts_anywhere), key in NAMES_ONLY_COLUMNS),
                               text, short_terms, long_terms, parts=parts, part_words=part_words,
                               names_only=key in NAMES_ONLY_COLUMNS, bare_parts_anywhere=bare_parts_anywhere)
               for key, texts in surfaces_by_key for text in texts):
            return True
        if not identifiers and not whole_identifiers:
            return False
        # An identifier is looked for in VALUES only, never in the keys of a JSON column, and takes no name part
        # and no form. One with a digit or an "@" is read as it always was; a bare word must be a whole token.
        short_ids, long_ids = split_terms(identifiers)
        return any(self._text_hits(memory, ("identifier",), text, short_ids, long_ids, whole_terms=whole_identifiers)
                   for _key, texts in keyed_surfaces(row, keys=False) for text in texts)

    @staticmethod
    def _text_hits(memory, reading, text, *arguments, **keywords) -> bool:
        """`text_hits(text, *arguments, **keywords)`, or inside a pass the answer it gave this pass for the same
        `reading` and text (NR166B cache 2).

        Why that is the same answer. `text_hits` reads nothing but its arguments, module constants and pure functions
        of them (the forms of a term set, remembered per boundary since NR175): it is a function. Within one boundary every argument but the
        text is fixed by `reading`: the name reading's term sets, parts and part words are this boundary's, set when
        it was built and never changed after, chosen by `name_parts`; `bare_parts_anywhere` and `names_only` are read
        only for their truth, and are in `reading`; the identifier reading has no other argument. The memory is this
        boundary's own (`rebind` starts a copy without one). And `_hits` itself is a disjunction, in a fixed order,
        of these calls over `keyed_surfaces(row)` (whole, and refused whole before any call is made) and then over
        `keyed_surfaces(row, keys=False)`, so a row of several texts is matched exactly as each of its texts alone,
        in that order: a kept answer replaces only a call that would return it, a raise is never kept, and the first
        raise is met at the same point as without the memory. A text that is not exactly a `str` is never kept."""
        if memory is None or type(text) is not str:
            return text_hits(text, *arguments, **keywords)
        key = (reading, hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest())
        kept = memory.texts.get(key)
        if kept is None:
            kept = memory.texts[key] = bool(text_hits(text, *arguments, **keywords))
        return kept

    def _linked(self, record_id, table, source_id, *, any_source=False):
        # Unknown legacy table labels are veto signals, not evidence that the
        # match belongs to a different supported family. Dataset collisions
        # similarly withhold because the mention schema has no dataset key.
        known = {"signal_objects", "conversation_messages", "ai_chat_messages", "conversations", "ai_chat_conversations"}
        return any(mention["record_id"] == record_id and mention["entity_id"] in self.ids
            and (mention["canonical_table"] not in known or mention["canonical_table"] == table)
            and (any_source or mention["source_id"] in (None, "", source_id)) for mention in self._mentions_by_record.get(record_id, ()))

    def _context(self, table, row, source_id, dataset_id):
        conversation = row.get("conversation_id")
        if not isinstance(conversation, str) or not conversation:
            raise PolicyError(UNAVAILABLE)
        key = (table, source_id, dataset_id, conversation)
        if key in self._context_cache:
            return self._context_cache[key]
        if table == "conversation_messages":
            args = (conversation, source_id, dataset_id)
            where = "WHERE conversation_id=? AND source_id=? AND dataset_id=?"
            parent = self._table("conversations", {"conversation_id", "source_id", "dataset_id"}, where=where, args=args, limit=1)
            roster = self._table("conversation_participants", {"conversation_id", "source_id", "dataset_id", "contact_id"}, where=where, args=args, limit=MAX_CONTEXT_ROWS)
            self._table(table, {"conversation_id", "source_id", "dataset_id", "sender_id"}, where="WHERE 0")
            siblings = [{"sender_id": item[0]} for item in self.conn.execute(
                f"SELECT DISTINCT sender_id FROM {table} {where} AND sender_id IS NOT NULL", args).fetchmany(MAX_CONTEXT_ROWS + 1)]
        elif table == "ai_chat_messages":
            args = (conversation, source_id)
            where = "WHERE conversation_id=? AND source_id=?"
            parent = self._table("ai_chat_conversations", {"conversation_id", "source_id", "owner_user_id"}, where=where, args=args, limit=1)
            roster = []
            siblings = []
        else:
            raise PolicyError(UNAVAILABLE)
        if len(parent) != 1 or len(siblings) > MAX_CONTEXT_ROWS:
            raise PolicyError(UNAVAILABLE)
        rows = [*parent, *roster, *siblings]
        # The veto reads every column of every row (the bookkeeping columns included).
        matched = any(item.get("contact_id") in self.contacts or item.get("sender_id") in self.contacts
                      or item.get("sender_id") in self.ids or self._hits(item, True, False) for item in rows)
        # Parent/ancestor record protection is a direct veto even without names.
        parent_table = "conversations" if table == "conversation_messages" else "ai_chat_conversations"
        matched |= self._linked(conversation, parent_table, source_id)
        matched |= self.conn.execute("SELECT 1 FROM owner_only_records WHERE canonical_table=? AND record_id=?",
                                     (parent_table, conversation)).fetchone() is not None
        # The revision is content-based (CONTEXT_REVISION_CONTRACT): the parent row and the roster without the
        # store's bookkeeping columns, and the distinct senders. A sync batch that only re-touches the
        # conversation leaves it unchanged; a new participant, a new sender or a changed column moves it.
        revision = digest({"contract": CONTEXT_REVISION_CONTRACT, "rows": rows_revision([[
            *_revision_rows(parent_table, parent), *_revision_rows("conversation_participants", roster), *siblings]])})
        self._context_cache[key] = (matched, revision)
        return matched, revision

    def _reply_context(self, table, row, source_id, dataset_id):
        """Only declared reply ancestors, never every nearby message's content."""
        rows, seen = [], set()
        reference = row.get("reply_to_message_id")
        while reference:
            if not isinstance(reference, str) or reference in seen or len(seen) >= MAX_DEPTH:
                raise PolicyError(UNAVAILABLE)
            seen.add(reference)
            where, args = "WHERE message_id=? AND source_id=? AND conversation_id=?", [reference, source_id, row.get("conversation_id")]
            if table == "conversation_messages":
                where += " AND dataset_id=?"
                args.append(dataset_id)
            found = self._table(table, {"message_id", "source_id", "conversation_id", "content"}, where=where, args=args, limit=1)
            if len(found) != 1:
                raise PolicyError(UNAVAILABLE)
            parent = found[0]
            if self.conn.execute("SELECT 1 FROM owner_only_records WHERE canonical_table=? AND record_id=?",
                                 (table, reference)).fetchone() is not None:
                raise PolicyError("entity_protected")
            if self._linked(reference, table, source_id):
                raise PolicyError("entity_protected")
            rows.append(parent)
            reference = parent.get("reply_to_message_id")
        return rows

    def observe(self, *, table, record_id, source_id, dataset_id, row):
        """Private owner preview may observe a veto; it cannot authorize release.

        Inside `one_pass`, an answer this pass already gave for the same key and token is given again (see there);
        the first answer is `_observe`'s, and so is every answer outside a pass."""
        if not self.active:
            return False, self.revision
        memory = self._pass
        if memory is None or not memory.usable():
            return self._observe(table=table, record_id=record_id, source_id=source_id, dataset_id=dataset_id, row=row)
        key = _observed_key(table, record_id, source_id, dataset_id, row)
        token = None if key is None else self._snapshot_token()
        if token is None:
            return self._observe(table=table, record_id=record_id, source_id=source_id, dataset_id=dataset_id, row=row)
        kept = memory.observed.get(key)
        if kept is not None and kept[0] == token:
            return kept[1]
        answer = self._observe(table=table, record_id=record_id, source_id=source_id, dataset_id=dataset_id, row=row)
        # Under the token read before it was made. Neither part of a token ever goes back, so an entry made while
        # the database moved is never served (and a refusal raised above is never kept).
        memory.observed[key] = (token, answer)
        return answer

    def _observe(self, *, table, record_id, source_id, dataset_id, row):
        """`observe` itself, for an active boundary: the row's own text and ids, the records linked to it, its
        conversation, roster and replies."""
        try:
            matched = self._hits(row, True, table in NAME_PART_TABLES)   # v8: every kind reads the name rule
            # Legacy identities that omit table/source can veto by record id;
            # they never prove a negative association.
            matched |= self._linked(record_id, table, source_id)
            if table == "signal_objects":
                payload = _decode(row.get("payload_json"))
                if not isinstance(payload, dict):
                    raise PolicyError(UNAVAILABLE)
                matched |= any(payload.get(key) in self.ids for key in ("subject_entity_id", "object_entity_id"))
                context_revision = self.revision
            elif table in CONTEXTLESS_TABLES:
                # A journal entry has no conversation, roster or replies: the whole row is its own
                # context, and `_hits` above already read every column of it (people, places, metadata),
                # on whole terms and on each part of a protected name.
                context_revision = self.revision
            else:
                context_matched, context_revision = self._context(table, row, source_id, dataset_id)
                matched |= context_matched
                replies = self._reply_context(table, row, source_id, dataset_id)
                matched |= any(self._hits(parent, True, False) for parent in replies)   # every column
                # A reply ancestor's revision is its reviewed surface (`_revision_rows`: the same exclusions
                # `evidence._row_revision` applies to the member itself), not its ingest bookkeeping.
                context_revision = digest({"context": context_revision,
                                           "replies": rows_revision([_revision_rows(table, replies)])})
            return matched, digest({"boundary": self.revision, "context": context_revision})
        except (sqlite3.Error, TypeError, ValueError, RecursionError):
            raise PolicyError(UNAVAILABLE) from None

    def check(self, **kwargs):
        """Veto the entire evidence item; return a private context revision."""
        matched, revision = self.observe(**kwargs)
        if matched:
            raise PolicyError("entity_protected")
        return revision

    def name_part_match_only(self, table, row) -> bool:
        """Whether the surface scan matches this row only through a part of a protected name, i.e. the
        whole-term scan alone would not (mention links and record ids are separate vetoes, not read here).

        A counter for the census: `entity_protected` stays one reason code, and this says how many of a
        family's withholds the name-part rule alone accounts for. Never a release path; False for an
        inactive boundary. Since v8 the rule is every table's, so `table` no longer narrows it."""
        if not self.active:
            return False
        return self._hits(row, True, table in NAME_PART_TABLES) and not self._hits(row)

    def mentions_protected(self, *texts) -> bool:
        """Whether any of these texts carries an Off-limits term: the same match ``legacy_veto`` applies
        to a row's surfaces, with the name parts and their forms (v8: every kind). For derived text (a claim a
        model is asked about, a goal, a fact's value, an interest label) that has no row of its own."""
        if not self.active:
            return False
        return self._hits({f"text_{i}": text for i, text in enumerate(texts) if isinstance(text, str)}, True, False)

    def item_names_protected(self, item, *, bare_parts_anywhere=False) -> bool:
        """Whether one ITEM of an answer names anything this boundary protects (the fourth round).

        An item is a value an answer is made of that is not itself a canonical row: a summary item, a score, a
        cluster, one row of a tool's answer. It may be nested. What is read, and nothing else:

          - every string VALUE in it, at any depth;
          - every KEY in it, at any depth, for NAMES only (the fifth round, review R3-L3): an answer can be keyed
            by a person (`{"message_counts": {"<a name>": 12}}`), and the row veto already reads the keys of a
            `_json` column this way. An IDENTIFIER is never matched against a key (ruling M): the keys are read
            as the keys of one JSON column, which `_hits` reads for names and leaves out for identifiers;
          - a value equal to a protected entity id, to a reached contact's id, or to the id of a record a protected
            entity is mentioned in: the id vetoes of `legacy_veto` and `_linked`;
          - a value that is the id of a message this boundary withholds, or of a conversation it reaches (the
            fifth round, review R3-M2; `carries_a_reached_id`): what a node derives from a conversation with a
            protected person (an index row, a summary, a fact, a count for the thread) names nobody and is not a
            message row, and carries the message's or the thread's id;
          - each value as text, by `_hits` with the name parts: the very match `legacy_veto` and
            `mentions_protected` make (a name as this module reads names, an identifier only as itself). A value
            held under a key ending `_json` that decodes as an object or an array is read as a JSON column is read
            here (its own keys for names, never for identifiers); values under a NAMES_ONLY_COLUMNS key, as that
            column.

        With `bare_parts_anywhere` a bare part of a name withholds in lower case too, as it does for a
        NAME_PART_TABLES row. An item this module's reading refuses (bytes, too deep, too large) raises
        PolicyError, as a row does: the caller withholds it."""
        if not self.active:
            return False
        row, names_only = {}, []
        keys = sorted(set(_item_keys(item)))
        if keys:
            row["item_keys_json"] = json.dumps(dict.fromkeys(keys))
        for index, (key, text) in enumerate(_item_values(item)):
            if self._an_id_of_theirs(text):
                return True
            if key in NAMES_ONLY_COLUMNS:
                names_only.append(text)
            elif key.endswith("_json") and _is_json_column(text):
                row[f"value_{index}_json"] = text
                # the ids a stored JSON column holds (a fact's evidence, an object's record id), keys left out
                if any(self._an_id_of_theirs(inner) for inner in _strings(_decode(text), keys=False)):
                    return True
            else:
                row[f"value_{index}"] = text
        for column in sorted(NAMES_ONLY_COLUMNS):
            if names_only:
                row[column] = "\n".join(names_only)
        return self._hits(row, True, bare_parts_anywhere)

    def _an_id_of_theirs(self, text) -> bool:
        """Whether one value of an item is an id that withholds the item: a protected entity's, a reached contact's,
        a record a protected entity is mentioned in, or a message or a conversation of theirs."""
        return (text in self.ids or text in self.contacts or text in self._mentions_by_record
                or self.carries_a_reached_id(text))

    def carries_a_reached_id(self, value) -> bool:
        """Whether `value` is the id of a message this boundary withholds, or of a conversation it reaches.

        For the item rule only (`item_names_protected`). The verdict on a message is this module's own, made the
        way a share's release makes it (`observe`: the row's text and ids, the records linked to it, its
        conversation, roster and replies); the verdict on a conversation is `_context`. Nothing is matched here.
        An id is a short text with no space in it; anything else is not looked up. Each id is looked up once for
        the life of this boundary: by primary key in each message table, and in each conversation table.

        A message table this database never made holds no such row (`_never_made`, the fresh-node rule). Any
        other fault raises PolicyError, as every read of this module does, and the caller withholds the item:
        among them a message whose conversation has no row to read a roster from."""
        if not self.active or not isinstance(value, str) or not value or len(value) > MAX_ID_CHARS:
            return False
        if any(ch.isspace() for ch in value):
            return False
        known = self._reached_ids.get(value)
        if known is None:
            known = self._reached_ids[value] = self._reaches(value)
        return known

    def _reaches(self, value) -> bool:
        try:
            for table, parents, parent_columns in (
                    ("conversation_messages", "conversations", {"conversation_id", "source_id", "dataset_id"}),
                    ("ai_chat_messages", "ai_chat_conversations", {"conversation_id", "source_id"})):
                for native in self._rows_or_none_made(table, {"message_id", "source_id", "conversation_id", "content"},
                                                      "message_id", value):
                    if self.observe(table=table, record_id=value, source_id=native.get("source_id"),
                                    dataset_id=native.get("dataset_id"), row=native)[0]:
                        return True
                for parent in self._rows_or_none_made(parents, parent_columns, "conversation_id", value):
                    if self._context(table, {"conversation_id": value}, parent.get("source_id"),
                                     parent.get("dataset_id"))[0]:
                        return True
        except (sqlite3.Error, TypeError, ValueError, RecursionError):
            raise PolicyError(UNAVAILABLE) from None
        return False

    def _rows_or_none_made(self, table, required, column, value) -> list:
        """The rows of `table` whose `column` is `value`; none when this database never made the table."""
        if self._absent_tables.get(table):
            return []
        try:
            return self._table(table, required, where=f"WHERE {column}=?", args=(value,), limit=MAX_ID_ROWS)
        except PolicyError:
            if not self._never_made(table):
                raise
            self._absent_tables[table] = True
            return []

    def _never_made(self, table) -> bool:
        """Whether this database never made one of the message tables, by the fresh-node rule and on that rule's
        own function (`evidence._copy_count`, BL-108): the database's own catalog, asked inside the caller's read
        transaction, lists nothing by the name. No second rule lives here. The table is first read as it is; only
        when SQLite itself says there is no such table is the other lane's function asked, and it answers 0 for
        that one fact alone. A view by the name, a name in another letter case, a table that cannot be read, a
        catalog that cannot be read and a caller that holds no read transaction are each a fault, and the row is
        withheld as before."""
        from .evidence import _copy_count

        try:
            self.conn.execute(f"SELECT 1 FROM {table} LIMIT 0")
            return False
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                return False
        try:
            return _copy_count(self.conn, table, "") == 0
        except sqlite3.Error:
            return False

    # --------------------------------------------------------------------------------- the owner's entity card

    def explain(self, entity_id) -> dict:
        """Whether this closure reaches the entity, and the first way it does: what the owner's entity card says
        (DR-18: owner paths only; never a share door). Only a boundary built with `explain=True` answers.

        Not reached: `{"effective": False, "listed": False}`. Reached: `listed` (its id is an entry's own), the
        `reason` of its first step (LISTED, MERGED, ALIAS, SAME_NAME), the whole `name` that step matched as
        the entity itself writes it, `via` (what that name or link came from: an entity, a merge, a contact, or the
        entry itself), `entry` (the Off-limits entry the chain starts from) and `steps` (how many links back to it).
        Nothing here changes what the boundary withholds; it reads only what the construction recorded."""
        trace = self._trace
        if trace is None:
            raise PolicyError(UNAVAILABLE)
        entity_id = str(entity_id or "")
        listed = {flag["entity_id"] for flag in trace.flags if flag.get("entity_id")}
        if entity_id and entity_id in listed:
            flag = next(flag for flag in trace.flags if flag.get("entity_id") == entity_id)
            return {"effective": True, "listed": True, "reason": LISTED, "entry": self._entry_view(flag),
                    "steps": 0}
        if not entity_id or entity_id not in self.ids:
            return {"effective": False, "listed": False}
        node = next((("entity", index) for index in trace.by_id.get(entity_id, ())
                     if index < trace.live and ("entity", index) in trace.reached), None)
        found = {"effective": True, "listed": False, "reason": None, "name": None, "via": None, "entry": None,
                 "steps": 0}
        if node is None:   # reached as an id with no live row of its own (an id only a merge record names)
            return found
        item = trace.reached[node]
        source = trace.source(item)
        found["reason"], found["name"] = self._first_step(node, item)
        found["via"] = self._node_view(*source, listed=listed) if source else None
        seen, steps = {node}, 1
        while source is not None and source[0][0] != "entry" and steps < EXPLAIN_MAX_STEPS:
            node = source[0]
            if node in seen or node not in trace.reached:
                source = None
                break
            seen.add(node)
            source, steps = trace.source(trace.reached[node]), steps + 1
        if source is not None and source[0][0] == "entry":
            found["entry"] = self._entry_view(trace.flags[source[0][1]])
            found["steps"] = steps
        return found

    def _first_step(self, node, item):
        """(reason, the whole name matched) for how `item` reached this live entity row."""
        kind, value = item
        if kind == "id":
            # Its own id, queued by something other than an entry (an entry's id would make it LISTED): a merge
            # record that names it as the entity another was merged into, or as one merged away.
            return MERGED, None
        row = self._trace.rows[node[1]]
        own = [row[key] for key in ("canonical_name", "normalized_name") if row.get(key)]
        for name in own:
            if value in {skeleton(spelling) for spelling in name_spellings(name)}:
                return SAME_NAME, row.get("canonical_name") or name
        for name in self._name_values(row):
            if value in {skeleton(spelling) for spelling in name_spellings(name)}:
                return ALIAS, name
        return SAME_NAME, None

    def _node_view(self, node, how, *, listed):
        trace = self._trace
        kind, index = node
        if kind == "entry":
            view = self._entry_view(trace.flags[index])
            return {"kind": "entry", **view, "listed": True, "how": how}
        if kind == "contact":
            row = trace.contacts[index]
            return {"kind": "contact", "contact_id": row.get("contact_id"), "name": row.get("display_name"),
                    "listed": False, "how": how}
        row = trace.rows[index]
        if index >= trace.live:   # a merge record: the entity it was merged into is the one that is still there
            return {"kind": "merge", "entity_id": row.get("merged_into") or None, "name": row.get("canonical_name"),
                    "listed": row.get("merged_into") in listed, "how": how}
        return {"kind": "entity", "entity_id": row.get("entity_id"), "name": row.get("canonical_name"),
                "listed": row.get("entity_id") in listed, "how": how}

    @staticmethod
    def _entry_view(flag):
        return {"entry_id": flag.get("blackhole_id"), "entity_id": flag.get("entity_id") or None,
                "name": flag.get("canonical_name") or flag.get("normalized_name")}

    def legacy_veto(self, table, row):
        """Observed native rows, before legacy projection/redaction.

        This is a veto only: it grants no permission and does not qualify a v2
        fact. Message context is recovered from its exact canonical identity,
        since legacy public rows can omit parent and sender fields.
        """
        if not self.active:
            return False
        texts = surfaces(row)
        if self._hits(row, True, table in NAME_PART_TABLES) or any(text in self.ids or text in self.contacts
                                                                    for text in texts):
            return True
        record_id = next((row.get(key) for key in ("record_id", "message_id", "id", "event_id", "entry_id", "contact_id", "entity_id") if row.get(key)), None)
        if record_id and self._linked(record_id, table, row.get("source_id"), any_source=row.get("source_id") is None):
            return True
        if table not in {"conversation_messages", "ai_chat_messages", "message_stream"}:
            return False
        if not isinstance(record_id, str) or not record_id:
            raise PolicyError(UNAVAILABLE)
        found = []
        for native_table in (["conversation_messages", "ai_chat_messages"] if table == "message_stream" else [table]):
            where, args = "WHERE message_id=?", [record_id]
            for key in ("source_id", "dataset_id"):
                if row.get(key) is not None and (key != "dataset_id" or native_table == "conversation_messages"):
                    where += f" AND {key}=?"
                    args.append(row[key])
            try:
                rows = self._table(native_table, {"message_id", "source_id", "conversation_id", "content"},
                                   where=where, args=args, limit=1)
            except PolicyError:
                # Each message table is made by its first writer, so a node that has only ever taken in one kind
                # of record never made the other kind's table. A table this database never made holds no row of
                # this id; any other reason the table could not be read still withholds (`_never_made`).
                if not self._never_made(native_table):
                    raise
                rows = []
            found.extend((native_table, native) for native in rows)
        if len(found) != 1:
            raise PolicyError(UNAVAILABLE)
        native_table, native = found[0]
        matched, _revision = self.observe(table=native_table, record_id=record_id,
            source_id=native.get("source_id"), dataset_id=native.get("dataset_id"), row=native)
        return matched


def effective_off_limits(conn, entity_id) -> dict:
    """The owner's entity card: whether sharing treats this entity as Off-limits, and why (`EntityBoundary.explain`).

    Read from the very closure a share builds (every entry, those carried and waiting too: what a share withholds),
    built afresh for this read and kept by nobody (DR-19). Owner paths only (DR-18): `reads.get_entity_detail` asks
    only when its guard sees everything, and no other caller gets the key at all.

    For a SAME_NAME entity it also says whether "this is the same thing: link it" can be offered: `link` (the entity
    to merge it into, keeping Off-limits) when that one is a live entity of the same kind, else `link_refused`
    ("different_kind": the node merges only like with like; "no_entity": the name comes from an entry or contact with
    no entity of its own). It never offers a way out of the name match: that loosens protection and needs its own
    ruling. Never raises: a list or spine it cannot read answers `{"effective": None, "unavailable": True}`."""
    opened = False
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN")
            opened = True
        found = EntityBoundary(conn, explain=True).explain(entity_id)
        if found.get("effective"):
            _with_kinds(conn, found, str(entity_id))
        return found
    except (PolicyError, sqlite3.Error):
        return {"effective": None, "listed": None, "unavailable": True}
    finally:
        if opened:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")


def _with_kinds(conn, found: dict, entity_id: str) -> None:
    """The kind of each entity the card names, and the link verdict for a SAME_NAME entity (`effective_off_limits`)."""
    views = [view for view in (found.get("via"), found.get("entry")) if view and view.get("entity_id")]
    ids = sorted({entity_id, *(view["entity_id"] for view in views)})
    marks = ",".join("?" for _ in ids)
    kinds = {row[0]: row[1] for row in
             conn.execute(f"SELECT entity_id, entity_type FROM entities WHERE entity_id IN ({marks})", ids)}
    for view in views:
        view["entity_type"] = kinds.get(view["entity_id"])
    if found.get("reason") != SAME_NAME:
        return
    via = found.get("via") or {}
    target = via.get("entity_id")
    if via.get("kind") == "contact" or not target or target == entity_id or target not in kinds:
        found["link_refused"] = "no_entity"
    elif str(kinds[target]) != str(kinds.get(entity_id)):
        found["link_refused"] = "different_kind"
    else:
        found["link"] = {"entity_id": target, "entity_type": kinds[target], "name": via.get("name")}
