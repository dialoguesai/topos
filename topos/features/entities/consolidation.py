"""Entity consolidation sweep: propose merge candidates for owner review.

Auto-merge stays conservative (a wrong person-merge is the spine's one
near-irreversible failure); this module finds the *likely* duplicates the
resolver deliberately refused to merge and queues them as review rows the
owner can approve or dismiss in the People tab:

  prefix    — single-token person name that prefixes another person's first
              name ("Jon" -> "Jonathan"); classic nickname/short-form split
  fuzzy     — token-set similarity in the review band [0.80, 0.92)
  embedding — name-embedding cosine >= 0.90 between same-type entities
              (catches variants token metrics miss: "AT & T" vs "ATT")

Embedding similarity runs only here (batch, affordable) — never at
resolve-time, where a per-mention model call would tax every ingest.
Dismissed pairs are never re-proposed.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from typing import Any, Dict, Iterator, List, Optional, Tuple

from ...storage.db.write_gate import batched_writes, commit_connection, with_db_write
from .resolver import (
    AUTO_MERGE_SCORE,
    MIN_MENTIONS_FOR_MERGE,
    REVIEW_SCORE,
    token_set_similarity,
)

logger = logging.getLogger("topos.features.entities.consolidation")

EMBED_MERGE_SCORE = 0.90
# Ignore one-off noise entities as merge *sources*. Defined in the resolver so
# both proposal paths — this sweep and EntityResolver._queue_review — hold the
# owner's queue to one bar.
_MIN_MENTIONS_FOR_SWEEP = MIN_MENTIONS_FOR_MERGE


def _decision_key_sql(alias: str = "r") -> str:
    """SQL for the *decision* a review row records, not the row itself.

    The queue is a list of questions for the owner ("are these two the same?"),
    but the table stores one row per sighting: the resolver queues a row every
    time a surface reappears at ingest, so one question can sit in the table
    hundreds of times. Everything owner-facing keys on the decision — the queue
    shows it once, and resolving it settles every row that recorded it.

    Merge rows carry both entity ids. Resolution rows carry only a surface (the
    entity for it is created at ingest and may not exist yet), so they key on
    the normalized surface instead.
    """
    return (
        f"{alias}.kind || '|' || COALESCE({alias}.subject_entity_id,"
        f" 'surface:' || lower(trim({alias}.surface_text)))"
        f" || '|' || {alias}.candidate_entity_id"
    )


# Rows the owner can actually act on: the candidate must still exist (entities
# merge and vanish, leaving reviews pointing at nothing), and a merge row's
# subject must too, or approving it would fail at merge time.
_ACTIONABLE_SQL = """
    FROM entity_review r
    JOIN entities c ON c.entity_id = r.candidate_entity_id
    WHERE r.status = ?
      AND (
        r.kind != 'merge'
        OR r.subject_entity_id IN (SELECT entity_id FROM entities)
      )
"""


def _existing_pairs(conn: sqlite3.Connection) -> set:
    """Pairs (in both directions) already queued, approved, or dismissed."""
    pairs = set()
    try:
        rows = conn.execute(
            "SELECT subject_entity_id, candidate_entity_id FROM entity_review WHERE kind='merge'"
        ).fetchall()
    except sqlite3.OperationalError:
        return pairs
    for a, b in rows:
        if a and b:
            pairs.add((str(a), str(b)))
            pairs.add((str(b), str(a)))
    return pairs


def _queue_merge(
    conn: sqlite3.Connection,
    *,
    subject_entity_id: str,
    candidate_entity_id: str,
    subject_name: str,
    score: float,
    reason: str,
) -> None:
    conn.execute(
        """
        INSERT INTO entity_review (
            review_id, surface_text, candidate_entity_id, score,
            kind, subject_entity_id, reason, status
        ) VALUES (?, ?, ?, ?, 'merge', ?, ?, 'pending')
        """,
        (
            f"rev_{uuid.uuid4().hex[:12]}",
            subject_name,
            candidate_entity_id,
            round(float(score), 4),
            subject_entity_id,
            reason,
        ),
    )


def ensure_name_embeddings(conn: sqlite3.Connection, *, limit: int = 2000) -> int:
    """Batch-embed canonical names for entities missing embedding_blob."""
    from ...engine.backends.huggingface import HuggingFaceAdapter

    rows = conn.execute(
        """
        SELECT entity_id, canonical_name FROM entities
        WHERE embedding_blob IS NULL AND mention_count >= ? AND is_self = 0
        ORDER BY mention_count DESC LIMIT ?
        """,
        (_MIN_MENTIONS_FOR_SWEEP, limit),
    ).fetchall()
    if not rows:
        return 0
    adapter = HuggingFaceAdapter()
    from ..signal.vector_codec import encode_f32

    written = 0
    updates: List[Tuple[bytes, str]] = []
    for start in range(0, len(rows), 64):
        batch = rows[start : start + 64]
        out = adapter.run_inference(
            {"texts": [str(r[1]) for r in batch]}, {"subtype": "embedding"}
        )
        vectors = out.get("vectors") or []
        if len(vectors) != len(batch):
            continue
        for (entity_id, _name), vector in zip(batch, vectors):
            updates.append((encode_f32([float(x) for x in vector]), entity_id))
    # Model inference stays outside the hold; one short gated pass lands blobs.
    with batched_writes(conn):
        for blob, entity_id in updates:
            conn.execute(
                "UPDATE entities SET embedding_blob=? WHERE entity_id=?",
                (blob, entity_id),
            )
            written += 1
    return written


def _load_sweep_entities(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    from ..signal.vector_codec import decode_vector

    rows = conn.execute(
        """
        SELECT entity_id, entity_type, canonical_name, normalized_name,
               mention_count, contact_id, embedding_blob
        FROM entities WHERE is_self = 0
        """
    ).fetchall()
    out = []
    for r in rows:
        vector = None
        if r[6]:
            try:
                vector = decode_vector(r[6], "f32")
            except Exception:
                vector = None
        out.append(
            {
                "entity_id": str(r[0]),
                "entity_type": str(r[1]),
                "name": str(r[2]),
                "normalized": str(r[3]),
                "mentions": int(r[4] or 0),
                "is_contact": r[5] is not None,
                "vector": vector,
            }
        )
    return out


def _merge_direction(a: Dict[str, Any], b: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """(subject=absorbed, candidate=kept).

    Contacts win outright, then fuller names ("Jonathan" keeps, "Jon" is
    absorbed — mention counts transfer in the merge, identity should be the
    richest form), then mention count as the tiebreak.
    """
    def keep_rank(e: Dict[str, Any]) -> tuple:
        return (
            e["is_contact"],
            len(e["normalized"].split()),
            len(e["normalized"]),
            e["mentions"],
        )

    if keep_rank(a) >= keep_rank(b):
        return b, a
    return a, b


def _scan_candidate_pairs(
    entities: List[Dict[str, Any]], *, use_embeddings: bool = True
) -> Iterator[Tuple[Dict[str, Any], Dict[str, Any], float, str]]:
    """Every pair the sweep's three rules flag, with its score and reason.

    The scan is separated from the queueing so the same rules can answer a
    second question: "would consolidation call these two the same person?".
    Affinity needs that answer (§3.1a defect B) but must not write review rows,
    load a model, or drift into its own private name-similarity heuristic.

    Yields the FULL fuzzy range, not just the review band — a subset pair like
    "robin" ⊂ "sierra yankee" scores 1.0 and so is never queued for review, yet
    it is exactly the alias an affinity edge must not be built on.
    """
    from ..signal.vector_math import cosine_similarity

    # Block by shared 3-char token prefix to bound comparisons. Must be short
    # enough that nickname pairs share a block ("jon" vs "jonathan" -> "jon").
    blocks: Dict[str, List[int]] = {}
    for idx, entity in enumerate(entities):
        for token in set(entity["normalized"].split()):
            if len(token) >= 3:
                blocks.setdefault(token[:3], []).append(idx)

    for indices in blocks.values():
        if len(indices) < 2 or len(indices) > 200:
            continue
        for i_pos in range(len(indices)):
            for j_pos in range(i_pos + 1, len(indices)):
                a, b = entities[indices[i_pos]], entities[indices[j_pos]]
                if a["entity_type"] != b["entity_type"]:
                    continue
                if a["mentions"] < _MIN_MENTIONS_FOR_SWEEP and b["mentions"] < _MIN_MENTIONS_FOR_SWEEP:
                    continue
                if a["normalized"] == b["normalized"]:
                    continue

                # prefix/nickname: single-token person name prefixing the
                # other's first token ("jon" -> "jonathan smith"/"jonathan")
                if a["entity_type"] == "person":
                    short, longer = (a, b) if len(a["normalized"]) <= len(b["normalized"]) else (b, a)
                    short_tok = short["normalized"]
                    long_first = longer["normalized"].split()[0]
                    if (
                        " " not in short_tok
                        and len(short_tok) >= 3
                        and long_first.startswith(short_tok)
                        and long_first != short_tok
                    ):
                        yield a, b, 0.85, "prefix:nickname_short_form"
                        continue

                sim = token_set_similarity(a["normalized"], b["normalized"])
                if sim >= REVIEW_SCORE:
                    yield a, b, sim, f"fuzzy:token_set_{sim:.2f}"
                    continue

                if use_embeddings and a["vector"] is not None and b["vector"] is not None:
                    cos = cosine_similarity(a["vector"], b["vector"])
                    if cos >= EMBED_MERGE_SCORE:
                        yield a, b, cos, f"embedding:name_cosine_{cos:.2f}"


def merge_candidate_pairs(conn: sqlite3.Connection) -> set:
    """Canonically-ordered entity pairs consolidation considers the same person.

    Read-only and model-free: it reuses the sweep's own rules over the name
    embeddings already stored, so a nightly rebuild can consult it without
    queueing reviews or paying for inference.

    Two sources, because neither alone is complete. Queued ``entity_review``
    rows carry pairs a past sweep found and the owner has not acted on; the
    live scan carries pairs the sweep would find now, including the subset
    names it deliberately never queues. ``dismissed`` rows are excluded on
    purpose — the owner saying "these are two different people" is exactly the
    statement that makes an affinity edge between them legitimate.
    """
    pairs: set = set()
    try:
        rows = conn.execute(
            """
            SELECT subject_entity_id, candidate_entity_id FROM entity_review
            WHERE kind = 'merge' AND status != 'dismissed'
            """
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    for a, b in rows:
        if a and b:
            left, right = str(a), str(b)
            pairs.add((left, right) if left < right else (right, left))

    for a, b, _score, _reason in _scan_candidate_pairs(_load_sweep_entities(conn)):
        left, right = a["entity_id"], b["entity_id"]
        pairs.add((left, right) if left < right else (right, left))
    return pairs


def propose_merges(conn: sqlite3.Connection, *, use_embeddings: bool = True) -> Dict[str, int]:
    """Scan for likely duplicates and queue merge-review rows."""
    if use_embeddings:
        try:
            embedded = ensure_name_embeddings(conn)
            logger.debug("name embeddings ensured: %d", embedded)
        except Exception as exc:  # noqa: BLE001 — sweep must work without models
            logger.debug("name embedding skipped: %s", exc)

    entities = _load_sweep_entities(conn)
    seen_pairs = _existing_pairs(conn)

    proposed = {"prefix": 0, "fuzzy": 0, "embedding": 0}
    queued_now: set = set()
    to_queue: List[Dict[str, Any]] = []

    def consider(a: Dict[str, Any], b: Dict[str, Any], score: float, reason: str) -> None:
        subject, candidate = _merge_direction(a, b)
        key = (subject["entity_id"], candidate["entity_id"])
        if key in seen_pairs or key in queued_now or (key[1], key[0]) in queued_now:
            return
        to_queue.append(
            {
                "subject_entity_id": subject["entity_id"],
                "candidate_entity_id": candidate["entity_id"],
                "subject_name": subject["name"],
                "score": score,
                "reason": reason,
            }
        )
        queued_now.add(key)
        proposed[reason.split(":")[0]] += 1

    for a, b, score, reason in _scan_candidate_pairs(entities, use_embeddings=use_embeddings):
        # At or above AUTO_MERGE_SCORE the resolver merges without asking, so
        # there is nothing left here for the owner to confirm.
        if reason.startswith("fuzzy:") and score >= AUTO_MERGE_SCORE:
            continue
        consider(a, b, score, reason)

    # The pairwise scan above is pure compute — collected first so the gate
    # only covers this short insert pass.
    with batched_writes(conn):
        for item in to_queue:
            _queue_merge(conn, **item)
    total = sum(proposed.values())
    return {**proposed, "total": total}


def list_review(
    conn: sqlite3.Connection, *, status: str = "pending", limit: int = 100
) -> List[Dict[str, Any]]:
    """One item per pending decision, oldest sighting representing each.

    Grouping happens in SQL so ``limit`` counts questions the owner has to
    answer rather than rows in the table. ``MIN(r.created_at)`` also picks which
    row represents the group: with exactly one min/max aggregate SQLite takes
    the bare columns from that same row, so the representative is always the
    sighting that first raised the question.

    Sweep proposals lead. Score is not comparable across kinds — a resolution
    row scores 1.0 when the resolver found *several* equally good matches and
    refused to choose, which says nothing about how much the answer is worth —
    so ordering on score alone pushed the duplicate people the panel exists to
    catch below hundreds of surface confirmations, off the visible page.
    """
    rows = conn.execute(
        f"""
        SELECT r.review_id, r.kind, r.score, r.reason, r.status,
               MIN(r.created_at) AS created_at,
               r.subject_entity_id, r.candidate_entity_id, r.surface_text,
               COUNT(*) AS occurrences
        {_ACTIONABLE_SQL}
        GROUP BY {_decision_key_sql()}
        ORDER BY (r.kind = 'merge') DESC, r.score DESC, r.created_at DESC
        LIMIT ?
        """,
        (status, max(1, min(int(limit), 500))),
    ).fetchall()

    def _entity_summary(entity_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not entity_id:
            return None
        row = conn.execute(
            "SELECT entity_id, entity_type, canonical_name, mention_count, contact_id IS NOT NULL"
            " FROM entities WHERE entity_id=?",
            (entity_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "entity_id": row[0],
            "entity_type": row[1],
            "canonical_name": row[2],
            "mention_count": row[3],
            "is_contact": bool(row[4]),
        }

    return [
        {
            "review_id": r[0],
            "kind": r[1],
            "score": r[2],
            "reason": r[3],
            "status": r[4],
            "created_at": r[5],
            "subject": _entity_summary(r[6]) or {"canonical_name": r[8]},
            "candidate": _entity_summary(r[7]),
            # How many sightings this one decision stands for; acting on the
            # item settles all of them.
            "occurrences": int(r[9] or 1),
        }
        for r in rows
    ]


def count_review(conn: sqlite3.Connection, *, status: str = "pending") -> int:
    """Total decisions awaiting the owner — the honest number behind the page.

    ``list_review`` is capped, so counting what it returned reports the page
    size as if it were the whole queue.
    """
    row = conn.execute(
        f"""
        SELECT COUNT(*) FROM (
            SELECT 1 {_ACTIONABLE_SQL} GROUP BY {_decision_key_sql()}
        )
        """,
        (status,),
    ).fetchone()
    return int(row[0] or 0)


def _decision_siblings(conn: sqlite3.Connection, review_id: str) -> List[str]:
    """Other pending rows recording the same decision as ``review_id``."""
    rows = conn.execute(
        f"""
        SELECT r.review_id FROM entity_review r
        WHERE r.status = 'pending' AND r.review_id != ?
          AND ({_decision_key_sql()}) = (
              SELECT {_decision_key_sql('t')} FROM entity_review t WHERE t.review_id = ?
          )
        """,
        (review_id, review_id),
    ).fetchall()
    return [str(r[0]) for r in rows]


def _settle_siblings(conn: sqlite3.Connection, siblings: List[str], status: str) -> None:
    """Carry one answer across every row that asked the same question.

    Must run inside the caller's write hold, alongside the target row's update.
    """
    for sibling_id in siblings:
        conn.execute(
            "UPDATE entity_review SET status=? WHERE review_id=? AND status='pending'",
            (status, sibling_id),
        )


def resolve_review(
    conn: sqlite3.Connection, review_id: str, *, action: str
) -> Dict[str, Any]:
    """approve -> merge subject into candidate; dismiss -> never re-propose.

    Two review kinds are approvable:
      * merge      — consolidation-sweep pair (subject + candidate ids);
      * resolution — resolver-queued surface match (surface_text + candidate
        only). Approving confirms "this surface IS that entity": the surface's
        own entity (created at ingest) merges into the candidate, or — when no
        separate entity exists — the surface becomes an alias.
    """
    row = conn.execute(
        "SELECT kind, subject_entity_id, candidate_entity_id, status, surface_text "
        "FROM entity_review WHERE review_id=?",
        (review_id,),
    ).fetchone()
    if row is None:
        raise LookupError(f"review not found: {review_id}")
    kind, subject_id, candidate_id, status, surface_text = row
    if status != "pending":
        raise ValueError(f"review already {status}")

    # The owner answers a question once, not once per sighting of it.
    siblings = _decision_siblings(conn, review_id)

    if action == "dismiss":
        with with_db_write():
            conn.execute(
                "UPDATE entity_review SET status='dismissed' WHERE review_id=?", (review_id,)
            )
            _settle_siblings(conn, siblings, "dismissed")
            commit_connection(conn)
        return {
            "review_id": review_id,
            "status": "dismissed",
            "also_settled": len(siblings),
        }

    if action != "approve":
        raise ValueError(f"unknown action: {action}")
    if not candidate_id:
        raise ValueError("review has no candidate entity to merge into")

    from .dossier import refresh_dossier_for_entity
    from .resolver import EntityResolver, normalize_name

    resolver = EntityResolver(conn)

    if kind == "resolution" or (kind != "merge" and not subject_id):
        surface = str(surface_text or "").strip()
        if not surface:
            raise ValueError("resolution review has no surface text")
        # The resolver created a separate entity for this surface at ingest —
        # find it by normalized name (never the candidate itself), and only
        # within the candidate's type.
        #
        # The resolver scores candidates within one entity_type and gives the
        # entity it mints that same type, so the surface's entity is always a
        # type-mate of the candidate. Matching on the name alone reached past
        # that and absorbed whichever same-named entity SQLite handed back
        # first: the live queue asked 478 times "is 'Unemployment Benefit
        # Services' the topic 'unemployment'?", and approving it would have
        # folded a 21-mention org into a mention-less topic hub. With no
        # type-mate the answer is an alias on the candidate, which is
        # recoverable; a merge is not.
        hit = conn.execute(
            "SELECT entity_id FROM entities"
            " WHERE normalized_name=? AND entity_id != ?"
            "   AND entity_type = (SELECT entity_type FROM entities WHERE entity_id=?)"
            " LIMIT 1",
            (normalize_name(surface), str(candidate_id), str(candidate_id)),
        ).fetchone()
        subject_id = hit[0] if hit else None
        if subject_id is None:
            # No separate entity — the confirmation is just an alias.
            with with_db_write():
                resolver._add_alias(str(candidate_id), surface)
                conn.execute(
                    "UPDATE entity_review SET status='approved' WHERE review_id=?", (review_id,)
                )
                _settle_siblings(conn, siblings, "approved")
                commit_connection(conn)
            # Self-gating — must not run under this hold.
            refresh_dossier_for_entity(conn, str(candidate_id))
            return {
                "review_id": review_id,
                "status": "approved",
                "kept": str(candidate_id),
                "alias_added": surface,
                "also_settled": len(siblings),
            }
    elif kind != "merge" or not subject_id:
        raise ValueError("only merge/resolution reviews can be approved")

    with with_db_write():
        resolver.merge_entities(str(candidate_id), str(subject_id))
        conn.execute(
            "UPDATE entity_review SET status='approved' WHERE review_id=?", (review_id,)
        )
        # Other sightings of this same question are answered too. Resolution
        # rows carry no subject id, so the stale sweep below cannot reach them.
        _settle_siblings(conn, siblings, "approved")
        # Any other pending reviews touching the absorbed entity are now stale.
        conn.execute(
            """
            UPDATE entity_review SET status='stale'
            WHERE status='pending'
              AND (subject_entity_id=? OR candidate_entity_id=?)
            """,
            (subject_id, subject_id),
        )
        commit_connection(conn)
    # Self-gating — must not run under this hold.
    refresh_dossier_for_entity(conn, str(candidate_id))
    return {
        "review_id": review_id,
        "status": "approved",
        "kept": str(candidate_id),
        "absorbed": str(subject_id),
        "also_settled": len(siblings),
    }


def split_surface(conn: sqlite3.Connection, entity_id: str, surface: str) -> Dict[str, Any]:
    """Owner unbind: split a surface's mentions OUT of an entity, permanently.

    The reverse of an accidental merge/bind (e.g. the resolver's unique-contact
    tier binding "Robin" to the contact "Sierra Yankee"):

      * mentions whose surface_text normalizes to ``surface`` move to a fresh
        entity named after the surface (created only when mentions exist);
      * a matching alias is removed from the source entity;
      * a permanent ``no_bind`` guard row is written — the resolver consults it
        so this surface can never resolve back to the source entity (token-
        subset names score 1.0, so every tier would otherwise re-merge them);
      * both mention counts recount. Edges/dossiers correct on the next graph
        rebuild.
    """
    from .resolver import EntityResolver, normalize_name

    row = conn.execute(
        "SELECT canonical_name, normalized_name, entity_type, aliases_json "
        "FROM entities WHERE entity_id=?",
        (str(entity_id),),
    ).fetchone()
    if row is None:
        raise LookupError(f"entity not found: {entity_id}")
    canonical_name, normalized_name, entity_type, aliases_json = row

    normalized = normalize_name(surface)
    if not normalized:
        raise ValueError(f"unresolvable surface: {surface!r}")
    if normalized == str(normalized_name):
        raise ValueError(
            "surface is the entity's own name — use exclude to stop tracking it entirely"
        )

    # Move matching mentions to a fresh entity.
    mention_rows = conn.execute(
        "SELECT mention_id, surface_text FROM entity_mentions WHERE entity_id=?",
        (str(entity_id),),
    ).fetchall()
    moved_ids = [
        str(mid) for mid, stext in mention_rows if normalize_name(str(stext or "")) == normalized
    ]

    new_entity_id: Optional[str] = None
    with batched_writes(conn):
        if moved_ids:
            resolver = EntityResolver(conn)
            new_entity_id = resolver._create_entity(str(surface).strip(), str(entity_type))
            placeholders = ",".join("?" for _ in moved_ids)
            conn.execute(
                f"UPDATE entity_mentions SET entity_id=? WHERE mention_id IN ({placeholders})",
                (new_entity_id, *moved_ids),
            )
            # Protection follows the mentions. Splitting a surface off a
            # black-holed entity moves records out of `blocked_record_ids()` —
            # the new entity is not in `blackholed_entity_ids()`, nothing binds
            # it, and the canonical rows survive untouched, so those records
            # become servable to every non-owner caller. The split is a
            # statement about identity, never about protection, so the new
            # entity inherits the flag at the same processing tier.
            from ..lifecycle.blackhole import BlackholeStore
            from ..lifecycle.derived_scrub import is_entity_protected

            if is_entity_protected(conn, str(entity_id)):
                store = BlackholeStore(conn)
                source = store.get(str(entity_id)) or {}
                store.blackhole_entity(
                    entity_ref=new_entity_id,
                    processing_tier=str(source.get("processing_tier") or "secure"),
                    note="inherited from a split of a protected entity",
                    # Inherited as it is: the split of an entry the upgrade carried and the owner has not acted
                    # on is carried and waiting too (never shared; nothing else changed), not a full entry made
                    # by a background pass.
                    carried=bool(source.get("carried_waiting")),
                )

        # Remove a matching alias from the source entity.
        alias_removed = False
        try:
            aliases = [a for a in (json.loads(aliases_json or "[]")) if isinstance(a, str)]
        except json.JSONDecodeError:
            aliases = []
        kept_aliases = [a for a in aliases if normalize_name(a) != normalized]
        if len(kept_aliases) != len(aliases):
            alias_removed = True
            conn.execute(
                "UPDATE entities SET aliases_json=?, updated_at=datetime('now') WHERE entity_id=?",
                (json.dumps(kept_aliases), str(entity_id)),
            )

        # Permanent guard: this surface never binds to the source entity again.
        conn.execute(
            """
            INSERT INTO entity_review
                (review_id, surface_text, candidate_entity_id, score, record_id,
                 status, created_at, kind, subject_entity_id, reason)
            VALUES (?, ?, ?, 1.0, NULL, 'approved', datetime('now'), 'no_bind', ?, 'owner split')
            """,
            (f"rev_{uuid.uuid4().hex[:16]}", normalized, str(entity_id), new_entity_id),
        )

        # Recount both sides.
        for eid in filter(None, [str(entity_id), new_entity_id]):
            conn.execute(
                "UPDATE entities SET mention_count = ("
                " SELECT COUNT(*) FROM entity_mentions m WHERE m.entity_id = entities.entity_id"
                "), updated_at=datetime('now') WHERE entity_id=?",
                (eid,),
            )

    return {
        "entity_id": str(entity_id),
        "surface": str(surface).strip(),
        "new_entity_id": new_entity_id,
        "mentions_moved": len(moved_ids),
        "alias_removed": alias_removed,
    }


def _tombstone_survivor(conn: sqlite3.Connection, absorb_id: str) -> Optional[str]:
    """Follow merge tombstones from ``absorb_id`` to the current survivor.

    Returns None when no tombstone exists (or the table has not been created
    yet). Used so a retry after a dropped response is a no-op success instead
    of ``entity not found``.
    """
    try:
        row = conn.execute(
            "SELECT merged_into FROM entity_merge_tombstones WHERE absorbed_entity_id=?",
            (absorb_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if not row:
        return None
    survivor = str(row[0] or "").strip()
    seen = {absorb_id}
    while survivor and survivor not in seen:
        seen.add(survivor)
        try:
            nxt = conn.execute(
                "SELECT merged_into FROM entity_merge_tombstones WHERE absorbed_entity_id=?",
                (survivor,),
            ).fetchone()
        except sqlite3.Error:
            break
        if not nxt:
            break
        survivor = str(nxt[0] or "").strip()
    return survivor or None


def _already_merged_payload(
    conn: sqlite3.Connection, keep_id: str, absorb_id: str
) -> Optional[Dict[str, Any]]:
    """Return a success payload when absorb is already folded into keep."""
    survivor = _tombstone_survivor(conn, absorb_id)
    if survivor is None:
        return None
    if survivor != keep_id:
        raise ValueError(
            f"already merged into {survivor}, not {keep_id}"
        )
    name = ""
    try:
        row = conn.execute(
            "SELECT canonical_name FROM entity_merge_tombstones WHERE absorbed_entity_id=?",
            (absorb_id,),
        ).fetchone()
        name = str(row[0] or "") if row else ""
    except sqlite3.Error:
        name = ""
    return {
        "kept": keep_id,
        "absorbed": absorb_id,
        "absorbed_name": name,
        "mentions_moved": 0,
        "already_merged": True,
    }


def merge_entity_pair(
    conn: sqlite3.Connection, keep_id: str, absorb_id: str, *, keep_off_limits: bool = False
) -> Dict[str, Any]:
    """Owner link: merge absorb_id into keep_id (drawer-driven inverse of split).

    Reuses EntityResolver.merge_entities for mentions/aliases/edges, then clears
    any no_bind guards between the pair so an explicit re-link after Unlink
    works. Pending reviews that touched the absorbed entity are marked stale.

    `keep_off_limits` is the owner's explicit "merge and keep Off-limits": a
    merge of an Off-limits entity with one that is not goes ahead, the merged
    entity is Off-limits, and the entry gains the other side's names in the same
    transaction (`EntityResolver.merge_entities`). Its clean-up then runs here,
    as marking an entity Off-limits runs it (the owner was told first, D4), and
    the answer's `off_limits` says what followed. Without it, such a merge
    refuses as before (400). Every write here is one transaction.

    Idempotent: a retry after the absorb row is gone (dropped response, double
    click) returns success when the tombstone already points at keep.
    """
    from .dossier import refresh_dossier_for_entity
    from .resolver import EntityResolver

    keep_id = str(keep_id).strip()
    absorb_id = str(absorb_id).strip()
    if not keep_id or not absorb_id:
        raise ValueError("keep_id and absorb_id are required")
    if keep_id == absorb_id:
        raise ValueError("cannot merge an entity into itself")

    started = time.monotonic()
    logger.info("entity_merge start keep=%s absorb=%s", keep_id, absorb_id)

    keep_row = conn.execute(
        "SELECT entity_type, canonical_name FROM entities WHERE entity_id=?",
        (keep_id,),
    ).fetchone()
    absorb_row = conn.execute(
        "SELECT entity_type, canonical_name FROM entities WHERE entity_id=?",
        (absorb_id,),
    ).fetchone()
    if keep_row is None:
        logger.warning("entity_merge keep_missing keep=%s absorb=%s", keep_id, absorb_id)
        raise LookupError(f"entity not found: {keep_id}")
    if absorb_row is None:
        replay = _already_merged_payload(conn, keep_id, absorb_id)
        if replay is not None:
            logger.info(
                "entity_merge already_merged keep=%s absorb=%s elapsed_ms=%.0f",
                keep_id,
                absorb_id,
                (time.monotonic() - started) * 1000,
            )
            return replay
        logger.warning("entity_merge absorb_missing keep=%s absorb=%s", keep_id, absorb_id)
        raise LookupError(f"entity not found: {absorb_id}")
    if str(keep_row[0]) != str(absorb_row[0]):
        raise ValueError(
            f"entity types must match (keep={keep_row[0]!r}, absorb={absorb_row[0]!r})"
        )

    mentions_moved = int(
        conn.execute(
            "SELECT COUNT(*) FROM entity_mentions WHERE entity_id=?",
            (absorb_id,),
        ).fetchone()[0]
    )
    absorb_name = str(absorb_row[1] or "")

    # One transaction: an entry that follows the merge (keep_off_limits) gains its names in the same commit as the
    # merge, and a failure part way rolls all of it back.
    with batched_writes(conn):
        # Clear no_bind guards between this pair (either direction) so the owner
        # can reverse a prior Unlink by explicitly linking again.
        conn.execute(
            """
            DELETE FROM entity_review
            WHERE kind='no_bind'
              AND (
                (candidate_entity_id=? AND subject_entity_id=?)
                OR (candidate_entity_id=? AND subject_entity_id=?)
              )
            """,
            (keep_id, absorb_id, absorb_id, keep_id),
        )
        # Pending reviews that referenced the absorbed entity are now stale.
        conn.execute(
            """
            UPDATE entity_review SET status='stale'
            WHERE status='pending'
              AND (subject_entity_id=? OR candidate_entity_id=?)
            """,
            (absorb_id, absorb_id),
        )

        resolver = EntityResolver(conn)
        followed = resolver.merge_entities(keep_id, absorb_id, keep_off_limits=keep_off_limits)

        # Also drop any leftover no_bind rows that still point at the deleted
        # absorb id as the blocked candidate (surface → absorb).
        conn.execute(
            "DELETE FROM entity_review WHERE kind='no_bind' AND candidate_entity_id=?",
            (absorb_id,),
        )
        commit_connection(conn)
    # Refresh only the survivor. A full significant-entity walk is a rebuild
    # job — doing it here held the write gate per dossier on the event loop
    # (2026-08-28: keepalive drop → browser "Failed to fetch").
    try:
        refresh_dossier_for_entity(conn, keep_id)
    except Exception:  # noqa: BLE001 — merge already committed
        logger.exception(
            "entity_merge dossier_refresh_failed keep=%s absorb=%s", keep_id, absorb_id
        )

    elapsed_ms = (time.monotonic() - started) * 1000
    logger.info(
        "entity_merge ok keep=%s absorb=%s mentions_moved=%s elapsed_ms=%.0f",
        keep_id,
        absorb_id,
        mentions_moved,
        elapsed_ms,
    )
    result = {
        "kept": keep_id,
        "absorbed": absorb_id,
        "absorbed_name": absorb_name,
        "mentions_moved": mentions_moved,
        "already_merged": False,
        "elapsed_ms": round(elapsed_ms),
    }
    if followed:
        result["off_limits"] = _clean_up_followed(conn, followed)
    return result


def _clean_up_followed(conn: sqlite3.Connection, followed: List[Dict[str, Any]]) -> Dict[str, Any]:
    """After a merge that kept Off-limits has committed: every share index is dropped (the protection moved, as for a
    new entry), and the clean-up of each full entry that gained names runs now, as the owner's mark runs it. A
    clean-up that fails is recorded on its entry (`rebuild_for_blackhole`) and retried like any other."""
    from ..lifecycle.blackhole import _purge_message_search
    from ..lifecycle.blackhole_rebuild import rebuild_for_blackhole

    if any(record.get("grew") for record in followed):
        _purge_message_search(conn)
    entries = []
    for record in followed:
        entry = {"entry_id": record.get("blackhole_id"), "grew": bool(record.get("grew")),
                 "notification_id": record.get("notification_id")}
        if record.get("grew") and not record.get("carried_waiting"):
            try:
                entry["rebuild"] = rebuild_for_blackhole(conn, str(record["blackhole_id"])).as_dict()
            except Exception:  # noqa: BLE001 -- the merge has committed; the entry stays pending and is retried
                logger.exception("entity_merge off_limits clean_up_failed entry=%s", record.get("blackhole_id"))
                entry["rebuild"] = {"status": "failed"}
        entries.append(entry)
    return {"kept": True, "entries": entries}


def container_swallowed_aliases(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """Place aliases a general container swallowed from a specific place.

    The resolver scored a contained token set as a perfect match, so any short
    place entity became a magnet for every longer name containing its tokens.
    ``place_similarity`` stops that happening again, but the merges already made
    recorded ALIASES, and an exact alias is matched at tier 2 — before fuzzy
    scoring ever runs. So the fixed code alone changes nothing for existing
    data; the aliases have to be split out.

    Two conditions, and the second is what keeps the repair safe:

      * the alias would no longer resolve to this entity under the fixed rule;
      * the entity's own name is strictly CONTAINED in the alias.

    Direction is the whole safeguard. A container swallowing a specific place
    ("Ashford" holding "Ashford Public Library") is the demonstrated defect. The
    reverse — a short alias on a longer entity, "Battery" on "Kestrel Park",
    "U.S" on "US" — usually IS the same place, and splitting those would destroy
    correct merges to fix nothing. Measured on the owner's node 2026-08-27 the
    unscoped sweep proposed 21 splits of which 4 were wrong, all 4 in the
    reverse direction; requiring containment leaves 17, and the losses stop.
    """
    from .resolver import AUTO_MERGE_SCORE, normalize_name, place_similarity

    out: List[Dict[str, Any]] = []
    rows = conn.execute(
        "SELECT entity_id, canonical_name, normalized_name, aliases_json"
        " FROM entities WHERE entity_type='place'"
    ).fetchall()
    for entity_id, canonical_name, normalized_name, aliases_json in rows:
        try:
            aliases = json.loads(aliases_json or "[]")
        except (ValueError, TypeError):
            continue
        own = str(normalized_name or "")
        own_tokens = set(own.split())
        if not own_tokens:
            continue
        for alias in aliases:
            alias_norm = normalize_name(str(alias))
            if not alias_norm or alias_norm == own:
                continue
            if not own_tokens < set(alias_norm.split()):
                continue
            score = place_similarity(alias_norm, own)
            if score >= AUTO_MERGE_SCORE:
                continue
            out.append({
                "entity_id": str(entity_id),
                "entity_name": str(canonical_name),
                "alias": str(alias),
                "score": round(float(score), 3),
            })
    return out


def split_container_swallowed_aliases(
    conn: sqlite3.Connection, *, dry_run: bool = True
) -> Dict[str, Any]:
    """Split every alias :func:`container_swallowed_aliases` identifies."""
    plan = container_swallowed_aliases(conn)
    stats: Dict[str, Any] = {"candidates": len(plan), "split": 0, "failed": 0, "items": plan}
    if dry_run:
        return stats
    for item in plan:
        try:
            split_surface(conn, item["entity_id"], item["alias"])
            stats["split"] += 1
        except (ValueError, LookupError) as exc:
            logger.warning(
                "could not split %r out of %s: %s", item["alias"], item["entity_name"], exc
            )
            stats["failed"] += 1
    return stats
