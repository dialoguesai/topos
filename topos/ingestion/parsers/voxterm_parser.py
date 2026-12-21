"""Parser for VoxTerm transcript segments (ui_stream / app_ingest).

Also the parser for connector-declared transcript sources that send the same flat shape. Two things
the messenger parser does not carry, because a transcript's speaker is a label, not a handle:

- ``sender_is_name``: the sender is a speaker name ("Me", "Juno"), so the contact step may link it
  to the owner or to an address-book person by name (``storage/canonical/conversations_tables.py``).
- ``is_owner`` (typed bool only) becomes ``is_from_self``. That is the app's say-so: it reaches the
  stored row only when the write came through an owner door (``canonical_pipeline.parser_vouches_for_self_flag``).

And one thing about the conversation rather than the line: where it took place. ``latitude``, ``longitude``,
``location_accuracy_m`` and ``location_taken_at`` (the names a Grow journal record uses) travel under
``CONVERSATION_PLACE_KEY`` to the conversations writer, which keeps them on the ``conversations`` row, owner-only
(``disclosure/coordinates.py``, DR-77). They never go into the message's metadata, which other readers see.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict

from ..sources.base import RawRecord
from ..validation.base import ValidationResult
from .base import NormalizedRecord, Parser
from .messenger_parser import _normalize_messenger_payload

logger = logging.getLogger("topos.ingestion.parser.voxterm")

#: The normalized record's key for its conversation's place: a dict of the four coordinate columns, all None to
#: clear the stored place, or absent to leave it (``disclosure.coordinates.place_update``). Read by
#: ``canonical_pipeline.build_staging_record`` and ``ConversationsTablesManager.upsert_message_batch`` only.
CONVERSATION_PLACE_KEY = "_conversation_place"


def _voxterm_to_messenger_shape(payload: Dict[str, Any], record_id: str) -> Dict[str, Any]:
    """Map flat VoxTerm segment fields to messenger parser input."""
    created_at = payload.get("event_at") or payload.get("created_at") or payload.get("ts")
    messenger = {
        "id": str(payload.get("message_id") or record_id),
        "message_id": str(payload.get("message_id") or record_id),
        "thread_id": str(payload.get("conversation_id") or ""),
        "conversation_id": str(payload.get("conversation_id") or ""),
        "role": "user",
        "sender_type": str(payload.get("sender_type") or "human"),
        "sender_id": payload.get("sender_id"),
        "content": str(payload.get("content") or ""),
        "created_at": created_at,
    }
    metadata: Dict[str, Any] = {}
    for key in ("origin_device", "batch_index", "segment_index", "location"):
        if payload.get(key) is not None:
            metadata[key] = payload[key]
    if metadata:
        messenger["_metadata"] = metadata
    # Only a typed flag: "true"/1 from a careless sender is no claim at all.
    if type(payload.get("is_owner")) is bool:
        messenger["is_from_me"] = payload["is_owner"]
    return messenger


@dataclass
class VoxtermTranscriptParser(Parser):
    """Parser for voxterm.transcript.v1 ui_stream records."""

    dataset_id: str
    _schema_id: str = "voxterm.transcript.v1"

    def parse(self, raw: RawRecord) -> NormalizedRecord:
        payload = raw.payload
        shaped = _voxterm_to_messenger_shape(payload, raw.record_id)
        normalized = _normalize_messenger_payload(shaped, shaped["message_id"], self.dataset_id)
        if normalized.get("sender_id"):
            normalized["sender_is_name"] = True
        from ...disclosure.coordinates import place_update

        place = place_update(payload)
        if place is not None:
            normalized[CONVERSATION_PLACE_KEY] = place
        return NormalizedRecord(record_id=normalized["message_id"], payload=normalized)

    def validate(self, record: RawRecord) -> ValidationResult:
        payload = record.payload
        if not isinstance(payload, dict):
            return ValidationResult(is_valid=False, errors=["Record must be a dict"], metadata={})
        errors = []
        if not str(payload.get("message_id") or payload.get("id") or record.record_id or "").strip():
            errors.append("Missing required field: message_id")
        if not str(payload.get("conversation_id") or "").strip():
            errors.append("Missing required field: conversation_id")
        if not str(payload.get("content") or "").strip():
            errors.append("Missing required field: content")
        if not (payload.get("event_at") or payload.get("created_at") or payload.get("ts")):
            errors.append("Missing required field: event_at (or created_at / ts)")
        if errors:
            return ValidationResult(is_valid=False, errors=errors, metadata={})
        return ValidationResult(is_valid=True, errors=[], metadata={})

    def schema_id(self) -> str:
        return self._schema_id
