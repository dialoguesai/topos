"""Bounded query inference via Engine (Appendix B)."""

from __future__ import annotations

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from typing import Any, Dict, Optional

from ..config.settings import settings
from ..engine.client import EngineClient, get_engine_client_or_local
from ..engine.tasks import ModelRequest, ProcessingTask

DEFAULT_MAX_CONTEXT_CHARS = 4000
DEFAULT_INFERENCE_TIMEOUT_SEC = 45.0
_INFERENCE_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="query_inference")

# Model context is a projection: adding a retrieval field does not authorize it
# as evidence. Semantic records are similarity signals only, regardless of the
# packet resolution chosen for separately classified derived facts.
INFERENCE_SEMANTIC_FIELDS = frozenset({
    "record_id", "source_id", "similarity", "signal_dimension", "event_at", "record_type",
})
_INFERENCE_SCORE_FIELDS = frozenset({
    "record_id", "source_id", "retrieval_source", "dimension", "signal_dimension",
    "value", "confidence", "score", "relevance_score", "event_at", "created_at",
    "topic", "label", "summary_text", "entity_text", "predicate", "valid_from", "valid_to",
    "altitude", "pack", "sensitivity", "fact_id", "owner_authored", "speaker_label",
})


#: A topic cluster's `centroid_preview` is the first 120 characters of its most
#: central member's own text (`topic_clustering._centroid_preview`): a quote of a
#: record, not a label the labeler computed. The context builder below hands the
#: model a cluster's label and score only; this keeps the quote out of the
#: inference packet those are read from as well.
INFERENCE_CLUSTER_TEXT_FIELDS = frozenset({"centroid_preview"})


def project_semantic_inference_hit(hit: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in hit.items()
            if key in INFERENCE_SEMANTIC_FIELDS and isinstance(value, (str, int, float, bool, type(None)))}


def strip_inference_cluster_text(cluster: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in cluster.items() if key not in INFERENCE_CLUSTER_TEXT_FIELDS}


def build_inference_context_packet(filtered_context: Dict[str, Any], *, max_chars: int = DEFAULT_MAX_CONTEXT_CHARS, packet_resolution: str = "scores_only") -> Dict[str, Any]:
    """Bound the context for the inference model, strongest evidence first.

    The retrieval packet lists `scores` LAST (after clusters/hits/graph), so a
    naive prefix truncation amputated exactly the evidence the model needed —
    it then honestly answered "unknown" to well-supported queries. Reorder to
    evidence-first and trim the low-signal furniture before cutting.

    INSERTION ORDER IS THE TRUNCATION-PRIORITY SYSTEM: json.dumps preserves it,
    and the char slice below eats the tail. Honesty metadata outranks evidence —
    evidence says what was found; honesty keys (`truncated`, `empty_cause`,
    `exclusion`) say what this packet CANNOT claim. Cutting them converts a
    bounded result into a false assertion, and they are needed precisely on the
    large packets that overflow the budget (a row cap fires on high-data queries;
    high-data queries are the ones that truncate) — so they go FIRST, before the
    evidence they qualify. Flagged by a peer session 2026-08-25 after the
    original copy-through check missed the serialization slice."""
    ctx = dict(filtered_context or {})
    compact: Dict[str, Any] = {}
    for key in ("scope_id", "access_mode"):
        if key in ctx:
            compact[key] = ctx[key]
    # Honesty metadata first — see docstring. These keys exist to prevent the model
    # reading an absence as a fact about the world; they must survive any cut.
    for key in ("truncated", "empty_cause", "exclusion", "time_window"):
        if key in ctx and ctx[key] is not None:
            compact[key] = ctx[key]
    # Packet resolution (F2.6 / owner decision 2026-08-25): at 'facts'/'facts_all' the
    # fact items carry content, and it is emitted as a STRUCTURED block with its own
    # budget instead of competing as flattened prose inside `scores`. The env flag is a
    # harness override only. See PLAN_DERIVATION_LAYER.md §2.6 BP2.
    if packet_resolution in ("facts", "facts_all") or os.environ.get(
        "TOPOS_FACTS_BLOCK", ""
    ).strip() in ("1", "true", "on"):
        fact_items = [s_ for s_ in (ctx.get("scores") or [])
                      if isinstance(s_, dict) and "fact" in str(s_.get("retrieval_source") or "")]
        if fact_items:
            block = []
            for it in fact_items[:12]:
                entry = {"fact": str(it.get("summary_text") or it.get("content") or "")[:160]}
                if it.get("predicate"):
                    entry["predicate"] = it.get("predicate")
                if it.get("value") is not None:
                    entry["value"] = str(it.get("value"))[:120]
                for k in ("valid_from", "valid_to", "altitude", "pack", "confidence"):
                    if it.get(k) is not None:
                        entry[k] = it.get(k)
                block.append(entry)
            compact["facts"] = block   # placed before scores: truncation hits it LAST
    scores = ctx.get("scores")
    if isinstance(scores, list) and scores:
        ranked = sorted(
            (s for s in scores if isinstance(s, dict)),
            key=lambda s: float(s.get("relevance_score") or 0.0),
            reverse=True,
        )
        compact["scores"] = [
            {key: value for key, value in score.items() if key in _INFERENCE_SCORE_FIELDS
             and isinstance(value, (str, int, float, bool, type(None)))}
            for score in ranked[:15]
        ]
    hits = ctx.get("semantic_hits")
    if isinstance(hits, list) and hits:
        strong = [h for h in hits if isinstance(h, dict) and h.get("similarity") is not None]
        strong.sort(key=lambda h: float(h.get("similarity") or 0.0), reverse=True)
        if strong:
            compact["semantic_hits"] = [project_semantic_inference_hit(hit) for hit in strong[:10]]
    clusters = ctx.get("topic_clusters")
    if isinstance(clusters, list) and clusters:
        compact["topic_clusters"] = [
            {k: c.get(k) for k in ("label", "relevance_score") if isinstance(c, dict)}
            for c in clusters[:3]
        ]
    # Unknown containers (including rows and arbitrary future metadata) have no
    # certified inference projection. Do not recursively copy them to the model.
    raw = json.dumps(compact, default=str, separators=(",", ":"))
    _cut_marker = " …[CONTEXT CUT AT CHAR LIMIT]"
    char_truncated = len(raw) > max_chars
    if char_truncated:
        # A bare slice hands the model invalid JSON that reads as a complete
        # packet. Say the cut happened, visibly, at the cut — INSIDE the budget:
        # max_chars is a promise to the caller (gap p4 guards it), so the
        # marker spends budget rather than exceeding it.
        raw = raw[: max_chars - len(_cut_marker)] + _cut_marker
    # `context_truncated` = THIS function cut the serialized string (renamed from
    # `truncated` 2026-08-25: it collided with the retrieval packet's row-cap
    # `truncated` dict — two meanings, one key, same return path; no committed
    # consumer read the old name).
    # Keep only descriptions present in the bounded model input. A general
    # score label (e.g. Memory/neutral) classifies a signal and names no place.
    descriptions = []
    for group, keys in (("scores", ("summary_text", "topic", "entity_text")),
                        ("facts", ("fact", "value")), ("topic_clusters", ("label",))):
        for item in compact.get(group, ()):
            fields = keys
            if group == "scores" and str(item.get("dimension") or "").casefold() == "places":
                fields = (*keys, "label")
            for key in fields:
                value = item.get(key)
                if not isinstance(value, str) or not value.strip():
                    continue
                if char_truncated:
                    field = json.dumps({key: value}, separators=(",", ":"))[1:-1]
                    if field not in raw:
                        continue
                descriptions.append(value)
    return {"context": raw, "context_truncated": char_truncated, "place_descriptions": descriptions}


def _place_answer_is_supported(answer: Any, descriptions: list[str]) -> bool:
    """Accept only place text the model could quote from its authorized descriptions."""
    candidates = answer if isinstance(answer, list) else [answer]
    # Token boundaries keep a partial name from matching inside another word.
    passages = [" " + " ".join(re.findall(r"\w+", text.casefold())) + " " for text in descriptions]
    for candidate in candidates:
        if not isinstance(candidate, str):
            return False
        text = candidate.strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}[^ ]*)?", text):
            return False
        phrase = " ".join(re.findall(r"\w+", text.casefold()))
        if phrase in ("", "yes", "no", "unknown") or not any(f" {phrase} " in passage for passage in passages):
            return False
    return bool(candidates)


def run_query_inference(
    *,
    query_text: str,
    context_packet: Dict[str, Any],
    scope_id: str,
    engine: Optional[EngineClient] = None,
    max_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
    timeout_sec: float = DEFAULT_INFERENCE_TIMEOUT_SEC,
    packet_resolution: str = "scores_only",
) -> Dict[str, Any]:
    bounded = build_inference_context_packet(context_packet, max_chars=max_chars, packet_resolution=packet_resolution)
    # Whether the evidence handed to the model was CUT. Computed since 2026-08-25 and, until now,
    # dropped at every one of this function's exits — so an answer written from a packet whose tail
    # was removed was indistinguishable from one written from the whole of it. A qualifier that
    # sits past the budget is exactly the kind of thing that changes an answer, and the reader had
    # no way to know it was missing. Carried on every return, including the failures, because a
    # deferred or errored turn that was ALSO truncated is worth knowing about.
    context_truncated = bool(bounded.get("context_truncated"))
    location_question = bool(re.match(r"where\b", query_text.lstrip(), re.IGNORECASE))
    result_fields = {"context_truncated": context_truncated}
    if location_question:
        result_fields["answer_type"] = "location"
        if not bounded["place_descriptions"]:
            return {**result_fields, "answer": "unknown", "confidence": 0.0}

    client = get_engine_client_or_local(engine)
    task = ProcessingTask(
        id=f"query_inf_{scope_id}",
        type="query_inference",
        subtype="query_inference",
        source_id=scope_id,
        record_ids=[],
        input={"query": query_text, "context": bounded["context"]},
        model_request=ModelRequest(provider="ollama", model=settings.ollama_query_model),
    )

    def _run() -> Any:
        return client.run(task)

    try:
        future = _INFERENCE_POOL.submit(_run)
        result = future.result(timeout=timeout_sec)
    except FuturesTimeoutError:
        return {"answer": "unknown", "confidence": 0.0, "deferred": True,
                "error": "inference_timeout", **result_fields}
    except Exception as exc:
        return {"answer": "unknown", "confidence": 0.0, "error": str(exc),
                **result_fields}

    if result.status == "deferred":
        err = getattr(result, "error", None) or (result.output or {}).get("error")
        out = {"answer": "unknown", "confidence": 0.0, "deferred": True,
               **result_fields}
        if err:
            out["error"] = err
        return out
    if result.status != "completed":
        return {"answer": "unknown", "confidence": 0.0, "error": result.error,
                **result_fields}
    out = result.output or {}
    answer = out.get("answer") or out.get("output") or "unknown"
    if location_question and not _place_answer_is_supported(answer, bounded["place_descriptions"]):
        return {**result_fields, "answer": "unknown", "confidence": 0.0}
    return {
        "answer": answer,
        "confidence": float(out.get("confidence") or 0.0),
        **result_fields,
    }
