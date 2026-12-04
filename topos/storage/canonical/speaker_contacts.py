"""Who a transcript speaker is: the owner, one address-book person, or only a label.

A transcript app names its speakers ("Me", "Juno", "Voice 2"). Keyed by that label,
every recording minted a contact of its own: the owner's lines became a contact
called "Me" beside the owner's own, and a person already in the address book got a
second, name-only contact. The people graph then held three strangers where there
were two known people and the owner.

Two rules, used by ``ConversationsTablesManager.upsert_message_batch`` for a record
whose sender is a speaker name (``sender_is_name``):

- **The owner.** A line stored as the owner's (``is_from_self``, which only an owner
  door can vouch for: ``ingestion/canonical_pipeline.parser_vouches_for_self_flag``)
  belongs to the dataset's own contact.
- **A person by name.** Any other label is matched against the owner's named
  contacts in every dataset of the same owner (the address book lives in another
  dataset than a Topos's app writes). A label links only when it names exactly one
  person: the full name, or a one-word label that is exactly one person's first
  name. Two people called the same, a label with a digit ("Voice 2") or brackets
  ("Me (live)"), or no match at all: the label stays a contact of its own, as before.

The contact a match gives lives in the writing dataset, under the same hash key the
address book's contact has. That key is how the node already ties one person across
datasets (a phone number hashes the same everywhere), so a person's texts and their
transcript lines meet on one contact. No contact is moved or merged here.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Dict, Optional, Set, Tuple

_CONTACT_KEY = ":contact:"
#: The hash a contact id ends in (``<dataset>:contact:<hash>``, or ``...:contact:import:<hash>`` for an address-book
#: import): sha1 of the identifier key, the same in every dataset.
_HASH_KEY = re.compile(r"[0-9a-f]{20}")
#: A label that is a placeholder, not a name: "Voice 2", "Speaker 1", "Me (live)".
_NOT_A_NAME = re.compile(r"[\d()\[\]{}]")


def _fold(text: str) -> str:
    return " ".join(str(text or "").split()).casefold()


def _owner_prefix(dataset_id: str) -> str:
    """The owner part of a dataset id (``<user>:topos:<id>``, ``<user>:default:<id>``)."""
    return str(dataset_id or "").split(":", 1)[0]


def self_contact_id(conn: sqlite3.Connection, dataset_id: str) -> str:
    """The dataset's own contact: the stored one, else the id a ``self`` sender gets."""
    row = conn.execute(
        "SELECT contact_id FROM contacts WHERE dataset_id = ? AND is_self = 1 ORDER BY contact_id LIMIT 1",
        (dataset_id,),
    ).fetchone()
    if row and row[0]:
        return str(row[0])
    return f"{dataset_id}{_CONTACT_KEY}{hashlib.sha1(b'handle:self').hexdigest()[:20]}"


def is_owner_contact(conn: sqlite3.Connection, contact_id: str) -> bool:
    row = conn.execute("SELECT is_self FROM contacts WHERE contact_id = ? LIMIT 1", (contact_id,)).fetchone()
    return bool(row and row[0])


@dataclass
class SpeakerNames:
    """The owner's named contacts, indexed by full name and by first name, each to hash keys."""

    full: Dict[str, Set[str]] = field(default_factory=dict)
    first: Dict[str, Set[str]] = field(default_factory=dict)
    names: Dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, conn: sqlite3.Connection, dataset_id: str) -> "SpeakerNames":
        out = cls()
        prefix = _owner_prefix(dataset_id)
        if not prefix:
            return out
        rows = conn.execute(
            "SELECT contact_id, display_name, dataset_id FROM contacts"
            " WHERE is_self = 0 AND display_name IS NOT NULL AND TRIM(display_name) != ''"
            " AND (dataset_id = ? OR dataset_id LIKE ? ESCAPE '\\')",
            (prefix, prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + ":%"),
        ).fetchall()
        # Prefer the name the writing dataset already shows, then any other, in a fixed order.
        for contact_id, display_name, row_dataset in sorted(rows, key=lambda r: (r[2] != dataset_id, str(r[0]))):
            contact_id = str(contact_id or "")
            if _CONTACT_KEY not in contact_id:
                continue
            key = contact_id.rsplit(":", 1)[1]
            if not _HASH_KEY.fullmatch(key):
                continue
            name = " ".join(str(display_name).split())
            folded = _fold(name)
            if not key or not folded:
                continue
            out.full.setdefault(folded, set()).add(key)
            out.first.setdefault(folded.split(" ", 1)[0], set()).add(key)
            out.names.setdefault(key, name)
        return out

    def match(self, label: str) -> Optional[Tuple[str, str]]:
        """(hash key, display name) of the one person ``label`` names, else None."""
        folded = _fold(label)
        if not folded or _NOT_A_NAME.search(folded):
            return None
        keys = self.full.get(folded)
        if not keys and " " not in folded:
            keys = self.first.get(folded)
        if not keys or len(keys) != 1:
            return None
        key = next(iter(keys))
        return key, self.names[key]
