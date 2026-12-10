"""Read queries over the entity spine (People tab backend).

Every entry point takes a required `guard`. It is keyword-only and has no
default on purpose: a black-hole filter that can be forgotten is a black-hole
filter that will be forgotten, and the failure mode of forgetting is a silent
leak. With no default, a call site that has not decided who is asking raises
`TypeError` instead of quietly serving protected rows.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Optional

from ..lifecycle.blackhole_guard import BlackholeGuard
from .dossier import load_dossier_for_entity
from .edges import (
    EDGE_SEMANTIC_AFFINITY,
    graph_activity_daily,
    graph_snapshot,
    top_edges,
)

_ENTITY_COLUMNS = (
    "entity_id, entity_type, canonical_name, aliases_json, identifiers_json,"
    " contact_id, is_self, first_seen, last_seen, mention_count"
)


def _row_to_entity(row: Any) -> Dict[str, Any]:
    def _json_list(raw: Any) -> List[str]:
        try:
            parsed = json.loads(raw or "[]")
            return [str(v) for v in parsed] if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []

    return {
        "entity_id": row[0],
        "entity_type": row[1],
        "canonical_name": row[2],
        "aliases": _json_list(row[3]),
        "identifier_count": len(_json_list(row[4])),
        "is_contact": bool(row[5]),
        "is_self": bool(row[6]),
        "first_seen": row[7],
        "last_seen": row[8],
        "mention_count": int(row[9] or 0),
    }


def list_entities(
    conn: sqlite3.Connection,
    *,
    guard: BlackholeGuard,
    q: Optional[str] = None,
    entity_type: Optional[str] = None,
    contacts_only: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> Dict[str, Any]:
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    where: List[str] = ["is_self = 0"]
    params: List[Any] = []
    if q and str(q).strip():
        where.append("(normalized_name LIKE ? OR aliases_json LIKE ?)")
        needle = f"%{str(q).strip().lower()}%"
        params.extend([needle, needle])
    if entity_type and str(entity_type).strip():
        where.append("entity_type = ?")
        params.append(str(entity_type).strip().lower())
    if contacts_only:
        where.append("contact_id IS NOT NULL")

    # Spliced into every query below — rows, total and the type histogram alike,
    # so a protected entity cannot be inferred from a count that fails to match
    # the rows it accompanies.
    bh_clause, bh_params = guard.sql_exclusion("entity_id")
    if bh_clause:
        where.append(bh_clause)
        params.extend(bh_params)
    where_sql = " AND ".join(where)

    total = conn.execute(
        f"SELECT COUNT(*) FROM entities WHERE {where_sql}", params
    ).fetchone()[0]
    rows = conn.execute(
        f"""
        SELECT {_ENTITY_COLUMNS} FROM entities
        WHERE {where_sql}
        ORDER BY mention_count DESC, canonical_name ASC
        LIMIT ? OFFSET ?
        """,
        (*params, limit, offset),
    ).fetchall()

    type_where = "is_self = 0" + (f" AND {bh_clause}" if bh_clause else "")
    type_rows = conn.execute(
        f"SELECT entity_type, COUNT(*) FROM entities WHERE {type_where} GROUP BY entity_type",
        bh_params,
    ).fetchall()

    return {
        "items": [_row_to_entity(r) for r in rows],
        "total": int(total),
        "limit": limit,
        "offset": offset,
        "type_counts": {str(t): int(n) for t, n in type_rows},
    }


def entity_card_aggregates(
    conn: sqlite3.Connection,
    entity_id: str,
    *,
    guard: BlackholeGuard,
) -> Dict[str, Any]:
    """Full-population counts a type-specific entity card reads.

    Separate from ``recent_mentions`` because they answer a different question.
    ``recent_mentions`` is a SAMPLE — twenty rows, newest first — and a card that
    derived "83% of this came from browsing" by counting a sample would be
    stating a measurement it had not made. Every count here is over the whole
    mention set.

    Two aggregates, because the card designs turn on two distinctions the spine
    already records and nothing has ever read:

    ``mention_sources``
        Mentions grouped by canonical table, with the owner-authored share. This
        is what separates an organization the owner *writes about* from one whose
        name appeared in a page title, a place they have *been* (``location_events``)
        from one they only ever talked about, and a project they *work on*
        (``activity_events``) from one they have only planned. The whole judgement
        line of six of the ten cards rests on it.

    ``neighbor_counts``
        Edges grouped by ``(edge_type, direction, neighbour type)``. The card needs
        "6 people around this" and "14 goals point at it", and ``connections`` is
        capped at twelve rows ordered by weight — a cap is the right answer for a
        list and the wrong one for a count.

    Direction is kept because it is load-bearing for at least one type: a
    conversation's ``participates_in`` (inbound, someone was there) and its
    ``mentions`` (outbound, someone was named) are different claims about a
    person, and a card that merged them would say a person who was discussed was
    in the room.
    """
    eid = str(entity_id)

    # A record that names a protected entity is withheld whole, so its mentions
    # of THIS entity cannot be counted either — otherwise the total silently
    # disagrees with the records the reader is allowed to open, and the size of
    # the disagreement is a signal about what was hidden. Inert for the owner UI,
    # where `sees_everything` short-circuits `blocked_record_ids` to an empty set.
    blocked_records = guard.blocked_record_ids()

    mention_rows = conn.execute(
        """
        SELECT record_id, COALESCE(canonical_table, ''), COALESCE(authored_by_owner, 0)
        FROM entity_mentions WHERE entity_id = ?
        """,
        (eid,),
    ).fetchall()

    by_table: Dict[str, Dict[str, int]] = {}
    for record_id, table, authored in mention_rows:
        if blocked_records and str(record_id) in blocked_records:
            continue
        # An unattributed mention is its own fact — bucketed under "" rather than
        # dropped, so the card's percentages are over the same denominator as its
        # total and cannot quietly exceed 100%.
        slot = by_table.setdefault(str(table), {"count": 0, "owner_authored": 0})
        slot["count"] += 1
        if int(authored or 0) == 1:
            slot["owner_authored"] += 1

    mention_sources = sorted(
        (
            {"table": table, "count": v["count"], "owner_authored": v["owner_authored"]}
            for table, v in by_table.items()
        ),
        key=lambda r: (-int(r["count"]), str(r["table"])),
    )

    # Counted in Python rather than pushed into a GROUP BY so the guard applies
    # per neighbour: a protected entity must not be counted, and a SQL count
    # would include it while the neighbour LIST beside it does not.
    edge_rows = conn.execute(
        """
        SELECT e.src_entity_id, e.dst_entity_id, e.edge_type,
               COALESCE(s.entity_type, ''), COALESCE(t.entity_type, ''),
               s.canonical_name, t.canonical_name
        FROM entity_edges e
        LEFT JOIN entities s ON s.entity_id = e.src_entity_id
        LEFT JOIN entities t ON t.entity_id = e.dst_entity_id
        WHERE (e.src_entity_id = ? OR e.dst_entity_id = ?) AND e.valid_to IS NULL
        """,
        (eid, eid),
    ).fetchall()

    tally: Dict[tuple, int] = {}
    for src, dst, edge_type, src_type, dst_type, src_name, dst_name in edge_rows:
        outbound = str(src) == eid
        other_id = dst if outbound else src
        other_type = dst_type if outbound else src_type
        other_name = dst_name if outbound else src_name
        if guard.blocks_entity_id(other_id) or guard.blocks_name(other_name):
            continue
        key = (str(edge_type), "out" if outbound else "in", str(other_type))
        tally[key] = tally.get(key, 0) + 1

    neighbor_counts = sorted(
        (
            {
                "edge_type": edge_type,
                "direction": direction,
                "entity_type": other_type,
                "count": count,
            }
            for (edge_type, direction, other_type), count in tally.items()
        ),
        key=lambda r: (-int(r["count"]), str(r["edge_type"]), str(r["entity_type"])),
    )

    return {"mention_sources": mention_sources, "neighbor_counts": neighbor_counts}


_CLUSTER_MEMBER_LIMIT = 12


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def _load_topic_cluster(
    conn: sqlite3.Connection, entity_id: str, canonical_name: str
) -> Optional[Dict[str, Any]]:
    """Cluster backing a topic hub — members are the evidence, not mentions.

    Hubs are minted as ``topic_{cluster_id}``. Related-name remints share the
    cluster label but have an ``ent_*`` id; those still join by label so the
    card can show the captions the hub was built from.
    """
    if not _table_exists(conn, "topic_clusters"):
        return None
    row = None
    if str(entity_id).startswith("topic_"):
        cluster_id = str(entity_id)[len("topic_") :]
        row = conn.execute(
            """
            SELECT cluster_id, label, dimension, member_count, source_mix_json,
                   label_terms_json, model, metadata_json
            FROM topic_clusters WHERE cluster_id=?
            """,
            (cluster_id,),
        ).fetchone()
    if row is None and canonical_name:
        row = conn.execute(
            """
            SELECT cluster_id, label, dimension, member_count, source_mix_json,
                   label_terms_json, model, metadata_json
            FROM topic_clusters WHERE label=? ORDER BY member_count DESC LIMIT 1
            """,
            (canonical_name,),
        ).fetchone()
    if row is None:
        return None
    try:
        source_mix = json.loads(row[4] or "{}")
        if not isinstance(source_mix, dict):
            source_mix = {}
    except (TypeError, ValueError):
        source_mix = {}
    try:
        label_terms = json.loads(row[5] or "[]")
        if not isinstance(label_terms, list):
            label_terms = []
    except (TypeError, ValueError):
        label_terms = []
    try:
        meta = json.loads(row[7] or "{}")
        if not isinstance(meta, dict):
            meta = {}
    except (TypeError, ValueError):
        meta = {}

    members: List[Dict[str, Any]] = []
    videos: Dict[str, int] = {}
    if _table_exists(conn, "topic_cluster_members"):
        has_segments = _table_exists(conn, "transcript_segments")
        if has_segments:
            member_rows = conn.execute(
                """
                SELECT m.record_id, m.source_id, m.text_preview,
                       s.transcript_id, s.event_at
                FROM topic_cluster_members m
                LEFT JOIN transcript_segments s ON s.segment_id = m.record_id
                WHERE m.cluster_id=?
                ORDER BY COALESCE(s.event_at, m.created_at)
                LIMIT ?
                """,
                (row[0], _CLUSTER_MEMBER_LIMIT),
            ).fetchall()
            for rec_id, source_id, preview, transcript_id, event_at in member_rows:
                members.append(
                    {
                        "record_id": rec_id,
                        "source_id": source_id,
                        "text_preview": preview,
                        "transcript_id": transcript_id,
                        "event_at": event_at,
                    }
                )
            for vid, count in conn.execute(
                """
                SELECT COALESCE(s.transcript_id, m.source_id), COUNT(*)
                FROM topic_cluster_members m
                LEFT JOIN transcript_segments s ON s.segment_id = m.record_id
                WHERE m.cluster_id=?
                GROUP BY 1
                ORDER BY COUNT(*) DESC
                """,
                (row[0],),
            ):
                if vid:
                    videos[str(vid)] = int(count)
        else:
            for rec_id, source_id, preview in conn.execute(
                """
                SELECT record_id, source_id, text_preview
                FROM topic_cluster_members WHERE cluster_id=?
                ORDER BY created_at LIMIT ?
                """,
                (row[0], _CLUSTER_MEMBER_LIMIT),
            ):
                members.append(
                    {
                        "record_id": rec_id,
                        "source_id": source_id,
                        "text_preview": preview,
                    }
                )

    return {
        "cluster_id": row[0],
        "label": row[1],
        "dimension": row[2],
        "member_count": int(row[3] or 0),
        "source_mix": source_mix,
        "label_terms": [str(t) for t in label_terms if t],
        "term_label": str(meta.get("term_label") or "").strip() or None,
        "label_model": str(meta.get("label_model") or "").strip() or None,
        "model": row[6],
        "members": members,
        "videos": [{"id": vid, "count": n} for vid, n in videos.items()],
    }


def get_entity_detail(
    conn: sqlite3.Connection,
    entity_id: str,
    *,
    guard: BlackholeGuard,
    mention_limit: int = 20,
    edge_limit: int = 12,
) -> Optional[Dict[str, Any]]:
    # A protected entity takes the same exit as one that was never stored. The
    # caller turns `None` into its ordinary not-found response, so "hidden from
    # you" and "never existed" are the same answer (D5) — no separate branch to
    # get wrong, and no forbidden-shaped error that only real entities can
    # produce.
    if guard.blocks_entity_id(entity_id):
        return None
    row = conn.execute(
        f"SELECT {_ENTITY_COLUMNS} FROM entities WHERE entity_id = ?",
        (str(entity_id),),
    ).fetchone()
    if row is None:
        return None
    entity = _row_to_entity(row)

    mentions = conn.execute(
        """
        SELECT record_id, source_id, canonical_table, surface_text, confidence, event_at
        FROM entity_mentions WHERE entity_id = ?
        ORDER BY COALESCE(event_at, created_at) DESC
        LIMIT ?
        """,
        (str(entity_id), max(1, min(int(mention_limit), 100))),
    ).fetchall()
    entity["recent_mentions"] = [
        {
            "record_id": m[0],
            "source_id": m[1],
            "canonical_table": m[2],
            "surface_text": m[3],
            "confidence": m[4],
            "event_at": m[5],
        }
        for m in mentions
    ]
    # A visible entity may be connected to a protected one: the neighbour list
    # and the dossier prose both name it, so both are filtered even though the
    # subject of this read is perfectly visible.
    #
    # Affinity edges are fetched separately: their weights are cosines in
    # [0, 1] and lose any mixed ORDER BY weight DESC ranking against evidence
    # counts. The drawer / selection panel render them as their own section.
    observed = [
        e
        for e in top_edges(conn, str(entity_id), limit=max(1, int(edge_limit)))
        if e.get("edge_type") != EDGE_SEMANTIC_AFFINITY
    ]
    affinity = top_edges(
        conn,
        str(entity_id),
        edge_type=EDGE_SEMANTIC_AFFINITY,
        limit=max(1, int(edge_limit)),
    )
    id_keys = ("entity_id", "src_entity_id", "dst_entity_id", "other_entity_id")
    name_keys = ("canonical_name", "name", "entity_name")
    entity["connections"] = guard.filter_rows(
        observed, id_keys=id_keys, name_keys=name_keys
    )
    entity["affinity_connections"] = guard.filter_rows(
        affinity, id_keys=id_keys, name_keys=name_keys
    )
    # Full-population counts for the type-specific cards. Attached to every
    # entity rather than branching on type here: the card layer decides what a
    # place does with `location_events` and what an org does with the
    # owner-authored share, and a read that guessed for it would have to be
    # changed every time a card learns a new question.
    entity.update(entity_card_aggregates(conn, str(entity_id), guard=guard))
    cluster = None
    if str(entity.get("entity_type") or "") == "topic":
        cluster = _load_topic_cluster(
            conn, str(entity_id), str(entity.get("canonical_name") or "")
        )
    if cluster:
        entity["cluster"] = cluster
        if not entity.get("recent_mentions"):
            entity["recent_mentions"] = [
                {
                    "record_id": m.get("record_id"),
                    "source_id": m.get("source_id"),
                    "canonical_table": "transcript_segments"
                    if m.get("transcript_id")
                    else None,
                    "surface_text": m.get("text_preview"),
                    "event_at": m.get("event_at"),
                    "transcript_id": m.get("transcript_id"),
                }
                for m in cluster.get("members") or []
            ]
        if not entity.get("mention_sources"):
            mix = cluster.get("source_mix") or {}
            caption_n = int(cluster.get("member_count") or 0)
            if caption_n and (
                "youtube_transcripts" in mix or any(m.get("transcript_id") for m in cluster.get("members") or [])
            ):
                entity["mention_sources"] = [
                    {
                        "table": "transcript_segments",
                        "count": caption_n,
                        "owner_authored": 0,
                    }
                ]
    dossier = load_dossier_for_entity(conn, str(entity_id))
    if isinstance(dossier, dict) and not guard.sees_everything:
        dossier = dict(dossier)
        if dossier.get("summary_text") is not None:
            dossier["summary_text"] = guard.withhold_if_mentions(dossier["summary_text"])
        # The neighbour list is a second, separate copy of the name — stripping
        # the prose and leaving this in place would have leaked it verbatim.
        # Structured entries (entity_id) are preferred; legacy string rows are
        # filtered by text scan so a pre-migration dossier cannot leak either.
        for key in ("top_connections", "affinity_connections"):
            rows = dossier.get(key)
            if not isinstance(rows, list):
                continue
            if rows and all(isinstance(r, str) for r in rows):
                dossier[key] = [
                    r for r in rows if not guard.text_mentions_blackholed(r)
                ]
            else:
                dossier[key] = guard.filter_rows(
                    rows,
                    id_keys=("entity_id",),
                    name_keys=("canonical_name", "name", "label", "entity_name"),
                )
    entity["dossier"] = dossier
    if guard.sees_everything:
        # The owner's card: whether sharing treats this entity as Off-limits, and why (on the list, linked to an
        # entry, or a whole name it shares with one), from the share's own closure. DR-18: owner paths only; every
        # other caller's answer has no such key at all.
        from ...permissions_v2.entity_boundary import effective_off_limits

        entity["off_limits"] = effective_off_limits(conn, str(entity_id))
    return entity


def entity_graph_activity(
    conn: sqlite3.Connection,
    *,
    guard: BlackholeGuard,
    min_weight: float = 0.0,
    since: Optional[str] = None,
    until: Optional[str] = None,
) -> Dict[str, Any]:
    """Daily edge-activity counts for the graph's time-scrubber density strip.

    The guard is pushed into the query (``sql_exclusion`` on BOTH ends of the
    relation) rather than applied to the result, because there is nothing to
    filter afterwards: a day bucket carries no entity id, and a bar whose height
    changes when a person is protected would announce that the person exists.
    """
    exclusions = [
        guard.sql_exclusion("src_entity_id"),
        guard.sql_exclusion("dst_entity_id"),
    ]
    return graph_activity_daily(
        conn,
        min_weight=max(0.0, float(min_weight)),
        since=(str(since).strip() or None) if since else None,
        until=(str(until).strip() or None) if until else None,
        exclusions=[pair for pair in exclusions if pair[0]],
    )


def entity_graph(
    conn: sqlite3.Connection,
    *,
    guard: BlackholeGuard,
    limit_nodes: int = 100,
    limit_edges: int = 300,
    min_weight: float = 0.0,
    include_closed: bool = False,
    as_of: Optional[str] = None,
    selection: str = "weight",
    offset: int = 0,
    event_after: Optional[str] = None,
    event_before: Optional[str] = None,
) -> Dict[str, Any]:
    snapshot = graph_snapshot(
        conn,
        limit_nodes=max(1, min(int(limit_nodes), 5000)),
        limit_edges=max(1, min(int(limit_edges), 20000)),
        min_weight=max(0.0, float(min_weight)),
        include_closed=bool(include_closed),
        as_of=(str(as_of).strip() or None) if as_of else None,
        selection=str(selection or "weight"),
        offset=max(0, int(offset or 0)),
        event_after=(str(event_after).strip() or None) if event_after else None,
        event_before=(str(event_before).strip() or None) if event_before else None,
    )
    if guard.sees_everything or not isinstance(snapshot, dict):
        return snapshot

    # Both ends of every edge, not just the node list: an edge pointing at a
    # removed node still says "someone is here", and its weight and type say
    # roughly who. Counts in `meta` are restated to match what is returned.
    nodes = guard.filter_rows(
        snapshot.get("nodes") or [],
        id_keys=("node_id",),
        name_keys=("label",),
    )
    edges = guard.filter_rows(
        snapshot.get("edges") or [],
        id_keys=("src_node_id", "dst_node_id"),
    )
    meta = dict(snapshot.get("meta") or {})
    meta["returned_nodes"] = len(nodes)
    meta["returned_edges"] = len(edges)
    return {**snapshot, "nodes": nodes, "edges": edges, "meta": meta}
