"""Mode-aware signal retrieval (PRD §8.5–8.7)."""

from __future__ import annotations

from contextvars import ContextVar

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from ..storage.adapters.factory import AdapterBundle
from . import narrowing as _N
from .entity_window import (
    REASON_DERIVED,
    REFUSAL_UNRESOLVED,
    DerivedWindow,
    derive_window_from_days,
    entity_anchor_intent,
)
from .exclusion import enforce_request_exclusions as _enforce_request_exclusions
from .exclusion import summarize_for_meta as _exclusion_meta
from .manifest import ScopeResolutionManifest
from .types import (
    MODE_RANK,
    AccessMode,
    RetrievalBundle,
    RetrievalError,
    RetrievalRequest,
)

logger = logging.getLogger(__name__)

_INFERENCE_EXCLUDED_KEYS = frozenset({"content", "text", "body"})
# Canonical rows carry the raw record text in topic/summary_text (see _load_canonical_summary_items).
# Inference must expose only the existence/relevance signal — never the raw text — so canonical
# score items are stripped of these too. Derived items (briefs, facts, clusters) keep topic/
# summary_text because those are computed labels, not raw content.
_INFERENCE_CANONICAL_EXCLUDED_KEYS = _INFERENCE_EXCLUDED_KEYS | frozenset({"topic", "summary_text"})
# Semantic hits carry raw chunk previews; inference keeps only the similarity/id signal.
_SUMMARY_ITEM_CAP = 25
# Work "working on lately" asks: keep authored goals visible without letting a
# dense user_goals corpus monopolize the summary cap (D3 diversity floor).
_WORK_GOAL_FUSION_CAP = 8
_SEMANTIC_HIT_LIMIT = 20
_CLUSTER_LIMIT = 5
_GOAL_SUMMARY_BOOST = 0.88
_VECTOR_WORK_SCOPE_DAMPEN = 0.55

# --- Query routing vocabulary ---------------------------------------------------------
# A query that names a surface ("what's on my calendar", "show my messages") makes that
# surface topically relevant per se: with no further content tokens it is a BROWSE of
# that surface (recent rows). Content tokens beyond the surface words are the actual
# ask and must match rows — an unmatched specific ask contributes nothing (absence
# honesty; the negative-control lane).
_SURFACE_INTENT_TERMS: Dict[str, Tuple[str, ...]] = {
    "conversation_messages": (
        "message", "texted", "text message", "chat", "conversation", "sms", "imessage",
    ),
    "ai_chat_messages": (
        "ai conversation", "ai chat", "assistant", "chatgpt", "prompt", "ai message",
    ),
    "calendar_events": (
        "calendar", "meeting", "schedule", "event", "appointment", "standup",
        "agenda", "busy", "free", "availability",
    ),
    "journal_entries": ("journal", "diary", "mood", "wrote", "writing"),
    "transcript_segments": (
        "podcast", "recording", "transcript", "caption", "youtube",
        "video", "episode", "lecture",
    ),
    "location_events": (
        "place", "where", "location", "visit", "went", "travel", "city", "cities",
    ),
    # NB: content words like 'github' are deliberately NOT surface terms — they
    # must stay in the residual so rows are matched by them (C21).
    "activity_events": (
        "brows", "website", "site", "url", "reading", "read", "looked", "looking",
        "visit", "online", "activity", "watched",
    ),
    "financial_transactions": (
        "spend", "spent", "transaction", "purchase", "bought", "money", "cost",
        "paid", "finance", "financial", "expense",
    ),
    "contacts": ("contact", "phone", "number", "email", "reach", "person", "people"),
    "contact_identifiers": ("contact", "phone", "number", "email", "identifier"),
    "profile_records": (
        "profile", "bio", "experience", "job", "work history", "resume", "employer",
        "certification", "education",
    ),
}
# Non-canonical surfaces that participate in the same routing decision.
# Keep this ≥ the work_context router lexicon for paraphrases that never say
# "goal" ("working toward", "projects", "roadmap") — otherwise goals load but
# fail the keep/floor gates and drown under vector/recent lanes.
_EXTRA_SURFACE_TERMS: Tuple[str, ...] = (
    "goal",
    "objective",
    "priorit",
    "working on",
    "working toward",
    "working towards",
    "working",
    "project",
    "roadmap",
)
_RECENCY_TERMS = frozenset(
    {"recent", "recently", "latest", "newest", "last", "today", "yesterday",
     "now", "current", "currently",
     # Aspect/temporal function words: "what have I BEEN working on LATELY"
     # frames recency — these must never act as discriminative content needles
     # (rare-token veto zeroed that everyday phrasing; 1.2.0 release battery).
     "been", "being", "lately", "nowadays", "these", "days"}
)

#: ABSOLUTE date framing. `_RECENCY_TERMS` covered relative time ("yesterday",
#: "lately") but nothing absolute, so "my work goals Aug 11 through Aug 16 2026" kept
#: `aug`, `2026`, `11`, `16` as discriminative content needles — tokens the retrieved
#: rows had to literally contain. No goal text contains "aug", so the rare gate
#: concluded "specific ask, nothing matches" and returned an honest empty lane.
#:
#: Live 2026-08-17: work_context:read answered a dateless "what am I working on" with
#: 25 items including the exact goals the owner wanted ("Keep running install tests for
#: the new multi Topos installer…", event_at 2026-08-16), and answered the SAME question
#: scoped to Aug 11–16 with nothing at all. Naming the window destroyed the lane it was
#: meant to narrow.
#:
#: Dates belong to the time-window machinery (`plan.time_range`,
#: `_prefer_time_window`), which already filters and annotates `in_time_window`. They
#: must not double as content.
_MONTH_TOKENS = frozenset(
    {"january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december",
     "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec"}
)
#: Range connectors, stripped ONLY when the query is date-scoped — "see it through" is
#: content, "Aug 11 through Aug 16" is framing, and only the surrounding date tells them
#: apart.
_DATE_RANGE_TERMS = frozenset({"through", "thru", "until", "till", "between", "during"})

#: OUTPUT SHAPE. The vocabulary that names the FORM the answer should take — its genre,
#: medium, persona, framework or unit of length. It describes the response, never the
#: rows, so it can only ever be absent from the corpus, and the rare-token gate reads
#: that absence as "the owner asked about something their data does not mention".
#:
#: Live 2026-09-05, home chat, work_context:read: "Take the work I have been doing
#: lately, and put it into a 3 stanza iambic pentameter poem for me" returned nothing —
#: `iambic` df 0, `pentameter` df 0, 63 evidence items dropped, `empty_cause`
#: gate_vetoed — while "what have I been working on lately" answered the SAME scope,
#: window and node with 25 items. The subject survived retrieval and the instruction
#: killed it: `work` was stripped as goals-surface vocabulary and `lately` as recency
#: framing, so the ONLY needles left were the poem's metre. The owner was told their
#: work data "might not be synced".
#:
#: Same principle as `_FIRST_PERSON_SHAPE_TOKENS` and `OVERHEARD_SHAPE_TOKENS`, applied
#: unconditionally because a transform can be asked of any scope: these words are
#: exempt from the ABSTENTION gate only. They stay in `_residual_content_tokens`, so
#: "find the poem I wrote about my dad" still matches rows on `poem` — what changes is
#: that a word naming the output can no longer VETO a lane, which is a loosening of an
#: abstention and can never manufacture a false answer. Fabricated subjects
#: ("zorblatt", "falconer") are untouched: they are not in this closed set.
_OUTPUT_SHAPE_TOKENS = frozenset(
    {
        # Verse and literary form, including metre — the reported failure.
        "poem", "poems", "poetry", "poetic", "verse", "verses", "stanza", "stanzas",
        "haiku", "sonnet", "sonnets", "limerick", "limericks", "couplet", "couplets",
        "quatrain", "ballad", "ode", "elegy", "eulogy", "acrostic", "epigram",
        "rhyme", "rhymes", "rhyming", "meter", "metre", "iambic", "iamb",
        "pentameter", "tetrameter", "hexameter", "trochaic", "trochee", "dactylic",
        "anapestic", "spondee", "blank", "freeform", "prose", "lyric", "lyrics",
        "shanty", "jingle", "haikus", "villanelle", "haibun",
        # Document, medium and artifact shape.
        "memo", "memos", "onepager", "essay", "letter", "postcard",
        "headline", "headlines", "tweet", "tweets", "caption", "captions", "blurb",
        "outline", "bullet", "bullets", "bulleted", "bulletpoint", "bulletpoints",
        "table", "tabular", "diagram", "infographic", "deck", "slide", "slides",
        "slideshow", "changelog", "readme", "newsletter", "pressrelease",
        "toast", "speech", "script", "screenplay", "monologue", "manifesto",
        "obituary", "limericks", "recipe", "checklist", "faq", "abstract",
        "markdown", "csv", "json", "yaml", "html", "latex",
        # Persona, register and tone — the curated core. Open-ended personas ("in the
        # voice of a 1920s radio announcer") are handled by the caller-side distiller,
        # which has the sentence and can strip the whole style span; a closed set can
        # only ever cover the common ones.
        "pirate", "pirates", "noir", "gonzo", "shakespeare", "shakespearean",
        "yoda", "cowboy", "surfer", "hipster", "gothic", "victorian", "medieval",
        "sarcastic", "sarcasm", "snarky", "deadpan", "wry", "whimsical", "campy",
        "dramatic", "melodramatic", "epic", "heroic", "tabloid", "eli5",
        # Analytic frameworks named as an output format.
        "swot", "raci", "kanban", "eisenhower", "premortem", "postmortem",
        "retrospective", "quadrant", "quadrants", "funnel", "matrix",
        # Units of length and structure. A count is a constraint on the answer, never
        # a topic: "3 stanza", "200 words", "exactly three sentences".
        "paragraph", "paragraphs", "sentence", "sentences", "section", "sections",
        "column", "columns", "line", "lines", "item", "items", "point", "points",
        "wordcount", "word", "words", "page", "pages", "part", "parts",
        "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
        "eleven", "twelve", "twenty", "dozen", "couple", "several",
        "first", "second", "third", "fourth", "fifth",
        # Generic shape nouns: what the answer IS, as opposed to what it is about.
        "summary", "summaries", "recap", "overview", "rundown", "writeup",
        "version", "draft", "drafts", "format", "style", "styles", "voice", "tone",
        "register", "wording", "phrasing", "thread", "post", "posts", "pager",
        "board", "todo", "done", "analysis", "breakdown", "mock", "mockup",
        # The DIRECTIVE VERBS. An imperative names the operation to perform, never the
        # subject to find, and every one of them can be df 0 on a small corpus — which
        # is why this class fails hardest on the newest nodes. Exempting them costs
        # nothing: an abstention gate has no business firing on the word "write".
        "take", "write", "writes", "wrote", "make", "makes", "turn", "put", "give",
        "compose", "craft", "create", "generate", "produce", "render", "build",
        "rewrite", "rephrase", "reword", "reformat", "convert", "translate",
        "summarize", "summarise", "describe", "explain", "narrate", "recount",
        "rank", "score", "rate", "phrase", "frame", "present", "package", "spin",
        "distill", "distil", "condense", "expand", "polish",
        # Register adverbs — the -ly forms the noun list above cannot reach.
        "sarcastically", "humorously", "dramatically", "poetically", "formally",
        "casually", "briefly", "concisely", "succinctly", "playfully",
        # Framing words that carry no topic of their own. "what I've been DOING" is the
        # same aspect marker as the `been`/`lately` already in `_RECENCY_TERMS`, and
        # "EXACTLY three sentences" / "LIKE a summary" qualify the instruction.
        "doing", "exactly", "like", "based", "using", "into",
    }
)


def _is_bare_integer(token: str) -> bool:
    """A pure number is a quantity, not a topic.

    "3 stanza", "200 words", "top 5" — the digit constrains the answer's size or rank.
    Vetoing a lane because the corpus contains no "200" is never the honest reading, and
    `_residual_content_tokens` already treats day numbers this way inside a date span.
    Content matching still sees it: this exempts the ABSTENTION only, so "issue 42"
    keeps filtering rows on 42 and simply stops being able to empty the lane by itself.
    """
    return token.isdigit()



def _facts_lane_weight() -> float:
    """BP1 (W1.2): the facts lane's fusion weight, config-overridable so the
    sweep calibrates by data instead of a hardcoded literal. Default 1.5 is the
    shipped behavior; the 2026-08-26 sweep readout lives in
    derivation-packs/pilot/w1_report.md."""
    import os
    try:
        return float(os.environ.get("TOPOS_FACTS_LANE_WEIGHT", "1.5"))
    except ValueError:
        return 1.5


def _is_year_token(token: str) -> bool:
    return len(token) == 4 and token.isdigit() and 1900 <= int(token) <= 2099


def _is_day_number_token(token: str) -> bool:
    return 1 <= len(token) <= 2 and token.isdigit() and 1 <= int(token) <= 31


def _surface_intent(table: str, query_lower: str) -> bool:
    return any(term in query_lower for term in _SURFACE_INTENT_TERMS.get(table, ()))


def _residual_content_tokens(tokens: List[str], tables: Optional[List[str]] = None) -> List[str]:
    """Query tokens that are the *content* of the ask — not surface names, not
    recency framing. These are what retrieved rows must actually match."""
    blobs = [
        " ".join(terms)
        for tbl, terms in _SURFACE_INTENT_TERMS.items()
        if tables is None or tbl in tables
    ]
    # The extra terms are the goals vocabulary — goal, objective, project,
    # roadmap, working on. They name the goals surface, and stripping them is
    # right when that surface is what the ask should route to.
    #
    # They were applied to every table, and no canonical table owns them, so on
    # a table without a goals surface they could only ever delete content and
    # never authorise the browse that compensates for deleting it. "What have I
    # been working on?" against a chat corpus lost every content token, matched
    # nothing, and returned silence — with 106 rows sitting in the FTS index.
    # In a chat message "project" and "working on" are simply words.
    owns_extra_surface = tables is None or any(
        set(_EXTRA_SURFACE_TERMS) & set(_SURFACE_INTENT_TERMS.get(tbl, ()))
        for tbl in tables
    )
    if owns_extra_surface:
        blobs.append(" ".join(_EXTRA_SURFACE_TERMS))
    surface_blob = " ".join(blobs)
    # Date-scoped asks: a month name or a year means the bare small integers are day
    # numbers the date parser already consumed, and the range words are framing. Judged
    # over the whole token list so "11" is content in "top 11 sites" and framing in
    # "Aug 11-16" — the surrounding date is the only thing that distinguishes them.
    date_scoped = any(
        token in _MONTH_TOKENS or _is_year_token(token) for token in tokens
    )
    out: List[str] = []
    for token in tokens:
        if token in _RECENCY_TERMS:
            continue
        if token in _MONTH_TOKENS or _is_year_token(token):
            continue
        if date_scoped and (_is_day_number_token(token) or token in _DATE_RANGE_TERMS):
            continue
        # Plural-insensitive: "goals"/"meetings" name the same surface as
        # "goal"/"meeting".
        if token in surface_blob or token.rstrip("s") in surface_blob:
            continue
        out.append(token)
    if tables and any(tbl == "transcript_segments" for tbl in tables):
        from .overheard import OVERHEARD_SHAPE_TOKENS

        out = [token for token in out if token not in OVERHEARD_SHAPE_TOKENS]
    return out


def _token_variants(token: str) -> List[str]:
    """Light suffix-stripped variants for df lookup and evidence matching.

    'journaling' must inherit the corpus frequency of 'journal' — an -ing/-ed/-s
    ask about an abundant concept is not a fabricated topic. Deliberately NOT a
    full stemmer: fabricated words produce fabricated stems (zorblatt → df 0
    either way), so the NH abstention guarantee is unaffected.
    """
    clean = re.sub(r"[^a-z0-9]", "", str(token).lower())
    variants = [clean]
    if len(clean) > 5 and clean.endswith("ing"):
        variants.append(clean[:-3])          # journaling → journal
        variants.append(clean[:-3] + "e")    # messaging → message
    if len(clean) > 4 and clean.endswith("ed"):
        variants.append(clean[:-2])
        variants.append(clean[:-1])          # committed-ish → keep simple
    if len(clean) > 3 and clean.endswith("es"):
        variants.append(clean[:-2])
        variants.append(clean[:-1])
    elif len(clean) > 3 and clean.endswith("s"):
        variants.append(clean[:-1])
    if len(clean) >= 5 and clean.endswith("e"):
        variants.append(clean[:-1])          # active → activ (matches 'activity')
    return [v for v in dict.fromkeys(variants) if len(v) >= 3]


def _rare_tokens(conn, tokens: List[str]) -> Dict[str, int]:
    """Tokens with low document frequency in the FTS index, mapped to their df —
    the discriminative part of a specific ask. df==0 means the term appears
    nowhere in the indexed corpus (fabricated topics). Porter stemming on both
    sides makes 'committed' meet 'commitment'. Iteration yields the tokens, so
    callers that only need membership can treat the result like a list.

    Output-shape vocabulary (`_OUTPUT_SHAPE_TOKENS`) is dropped before the df pass. A
    word that names the form of the answer is absent from the corpus by construction,
    and every consumer of this map is an abstention gate."""
    if conn is None or not tokens:
        return {}
    from ..features.signal.vector_settings import rare_token_df_max

    df_max = rare_token_df_max()
    try:
        total_row = conn.execute("SELECT count(*) FROM signal_embeddings_fts").fetchone()
        if not total_row or int(total_row[0]) < df_max * 10:
            # An empty/tiny FTS index carries no frequency signal — treating
            # every token as rare would abstain on everything (fresh DBs,
            # seeded test corpora).
            return {}
    except Exception:
        return {}
    rare: Dict[str, int] = {}
    for token in tokens:
        if token in _OUTPUT_SHAPE_TOKENS or _is_bare_integer(token):
            # Names the shape of the ANSWER, not the content of a row (see
            # `_OUTPUT_SHAPE_TOKENS`). Never discriminative, so never a veto: this is
            # the one place all three access modes and both the flat and per-part gate
            # forms read through, which is why the exemption lives here and not at the
            # four call sites that each compute their own needles.
            continue
        variants = _token_variants(token)
        if not variants:
            continue
        # df = max over light morphological variants: 'journaling' inherits
        # the frequency of 'journal' (the docstring long promised stemming;
        # the implementation matched the exact token only).
        df = 0
        for clean in variants:
            try:
                row = conn.execute(
                    "SELECT count(*) FROM signal_embeddings_fts WHERE signal_embeddings_fts MATCH ?",
                    (f'"{clean}"',),
                ).fetchone()
            except Exception:
                return {}  # no FTS index (fresh DB) — treat nothing as rare
            df = max(df, int(row[0]) if row else 0)
        if df < df_max:
            rare[token] = df
    return rare


def _needle_token_groups(
    needle_text: str, needle_parts: Optional[List[str]] = None
) -> List[List[str]]:
    """Residual content tokens PER PART of the request.

    A multi-part request ("1) what did I ship 2) how did I sleep") has one needle set
    per part, not one flattened set. The flattened set is what killed the gate in
    production: `_rrf_fuse_summary_lists` vetoes when ANY token is unevidenced, so a
    specific ask in part A empties the lane part B was asking about — the gate fires on
    everything or nothing, and never on the one section it was meant to protect.

    No parts (every caller today) → exactly one group from `needle_text`, which is the
    pre-existing single-needle behaviour token-for-token.
    """
    parts = [str(p or "").strip() for p in (needle_parts or [])]
    parts = [p for p in parts if p]
    if not parts:
        parts = [needle_text] if str(needle_text or "").strip() else []
    return [_residual_content_tokens(_query_tokens(part)) for part in parts]


def _rare_token_groups(conn, groups: List[List[str]]) -> List[Dict[str, int]]:
    """`_rare_tokens` per group, over ONE df pass on the union.

    Per-part gating must not cost a df lookup per part: the frequency of a token does
    not depend on which part asked for it, so the union is looked up once and split.
    """
    union = list(dict.fromkeys(token for group in groups for token in group))
    rare = _rare_tokens(conn, union)
    return [{t: rare[t] for t in group if t in rare} for group in groups]


def _item_text_blob(item: Dict[str, Any]) -> str:
    # `tag` carries a stat insight's entire content; omitting it meant NO stat
    # item could ever evidence a rare token, so aggregate asks with a low-df
    # content word were vetoed wholesale (C11, 1.2.0 release battery).
    return " ".join(
        str(item.get(f) or "")
        for f in ("topic", "summary_text", "content", "text_preview", "content_preview", "tag", "label")
    ).lower()


def _resolve_plan_now(request: RetrievalRequest) -> Optional[datetime]:
    """Reference instant for temporal planning: request.now, then the
    TOPOS_QUERY_NOW env (eval harness injection), else None → wall clock."""
    for raw in (getattr(request, "now", None), os.environ.get("TOPOS_QUERY_NOW")):
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        if isinstance(raw, datetime):
            return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
        try:
            parsed = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            logger.debug("unparseable query now=%r ignored", raw)
    return None


# --- Record roles (P3.3 / PLAN_PROVENANCE_SPLIT) ---------------------------------------
# Query-side authorship checks mirror contract 1 (features/provenance/roles):
# conversation_messages — is_from_self / sender_id=='self'; ai_chat_messages —
# sender_type in ('human','user'). The roles module is preferred when
# importable; the local rules keep this half working standalone.
_MESSAGE_TABLES = frozenset({"conversation_messages", "ai_chat_messages"})

# Head-nouns / framing verbs of a first-person ask ("my hobbies", "who do I
# talk to") describe the KIND of answer wanted, never row content — like the
# answer-shape words in the token stoplist, they must not trip the rare-token
# abstention gate when first_person_intent is set. They still participate in
# matching (fact search, canonical contains).
_FIRST_PERSON_SHAPE_TOKENS = frozenset(
    {
        "opinion", "opinions", "belief", "beliefs", "stance", "stances",
        "view", "views", "interest", "interests", "interested",
        "hobby", "hobbies", "preference", "preferences", "style",
        "goal", "goals", "think", "feel", "believe",
        "people", "talk", "talked", "talking", "interact", "interacted",
        "interaction", "interactions",
        # Work-context answer shape ("what am I working toward / which projects")
        "project", "projects", "working", "toward", "towards",
        "focused", "focus", "roadmap", "priority", "priorities",
        # Mood / emotion ask shape (D1.8 — message_emotions contributor)
        "mood", "moods", "emotion", "emotions", "feeling", "feelings",
        "emotional", "wellbeing", "well-being",
    }
)

# Lexical cues that should load the role-filtered message_emotions aggregate.
_MOOD_EMOTION_TERMS: Tuple[str, ...] = (
    "mood",
    "moods",
    "emotion",
    "emotions",
    "feeling",
    "feelings",
    "felt",
    "emotional",
    "anxious",
    "anxiety",
    "stress",
    "stressed",
    "wellbeing",
    "well-being",
)


def _mood_emotion_intent(query_text: str) -> bool:
    q = (query_text or "").lower()
    return any(term in q for term in _MOOD_EMOTION_TERMS)


def _roles_owner_authored(table: str, row: Dict[str, Any]) -> Optional[bool]:
    try:
        from ..features.provenance.roles import owner_authored

        return bool(owner_authored(row, table=table))
    except Exception:
        return None


# Subject attribution for belief/interest asks: an owner-AUTHORED message can be
# ABOUT a third party ("Her interests are…", "my friend is vegan"). record_role
# captures WHO WROTE it (P4), not WHO IT'S ABOUT (P2); a first-person "what do I
# like/think" must not answer from the owner's description of someone else.
_BELIEF_STRONG_SELF = re.compile(r"\b(i|i'm|im|i've|ive|i'd|id|i'll|ill|me|myself|mine)\b")
_BELIEF_OTHER_PRONOUN = re.compile(r"\b(she|he|they|her|hers|his|him|them|their|theirs)\b")
_BELIEF_MY_RELATION = re.compile(
    r"\bmy (friend|friends|sister|brother|mom|mother|dad|father|wife|husband|"
    r"partner|spouse|colleague|colleagues|coworker|coworkers|boss|roommate|"
    r"neighbor|neighbour|cousin|aunt|uncle|kid|kids|son|daughter|buddy|pal|"
    r"mate|girlfriend|boyfriend|gf|bf|team|manager|client|teacher|professor)\b"
)
_BELIEF_MY = re.compile(r"\bmy\b")


def _belief_about_other(text: str) -> bool:
    """True when an owner-authored message is ABOUT a third party (so it must not
    answer a first-person belief/interest ask). Conservative: only True when a
    third-party subject is present AND there is NO first-person self-reference —
    'my sister and I both love hiking' and 'talked to her about my climbing' stay
    (they carry self-reference); 'Her interests are…' and 'my friend is vegan' go."""
    t = (text or "").lower()
    if not t.strip():
        return False
    my_relations = len(_BELIEF_MY_RELATION.findall(t))
    my_total = len(_BELIEF_MY.findall(t))
    has_my_topic = my_total > my_relations  # a 'my <topic>' not consumed by a relation
    self_ref = bool(_BELIEF_STRONG_SELF.search(t)) or has_my_topic
    other_ref = bool(_BELIEF_OTHER_PRONOUN.search(t)) or my_relations > 0
    return other_ref and not self_ref


def _message_row_owner(
    table: str,
    row: Dict[str, Any],
    conn: Optional[Any] = None,
    cache: Optional[Dict[str, Optional[bool]]] = None,
) -> Optional[bool]:
    """True/False for message-table rows, None for non-message rows.

    Canonical list specs alias away is_from_self, so conversation rows whose
    sender_id is a raw identifier (not 'self') fall back to a record_id lookup
    before failing toward NOT-authored (contract 1: never guess authored)."""
    if table == "ai_chat_messages":
        sender_type = str(row.get("sender_type") or "").strip().lower()
        if sender_type in ("human", "user"):
            # 'human' is the owner only when an owner door wrote the row
            # (features/provenance/writer_class.py). List specs do not select
            # the column, so look it up by record id when the row lacks it.
            if "writer_class" in row:
                from ..features.provenance.writer_class import is_owner_writer

                return is_owner_writer(row.get("writer_class"))
            record_id = str(row.get("record_id") or row.get("message_id") or "")
            if conn is not None and record_id:
                looked_up = _record_owner_authored(conn, record_id, cache)
                if looked_up is not None:
                    return looked_up
            return True
        if sender_type:
            return False
        verdict = _roles_owner_authored(table, row)
        return verdict if verdict is not None else None
    if table == "conversation_messages":
        # is_from_self / sender_id 'self' are the owner only when an owner door
        # wrote the row (features/provenance/writer_class.py).
        if row.get("is_from_self") is not None:
            return row.get("is_from_self") in (1, True, "1") and _written_by_owner_door(conn, table, row)
        sender_id = str(row.get("sender_id") or "").strip().lower()
        if sender_id == "self":
            return _written_by_owner_door(conn, table, row)
        record_id = str(row.get("record_id") or row.get("message_id") or "")
        if conn is not None and record_id:
            looked_up = _record_owner_authored(conn, record_id, cache)
            if looked_up is not None:
                return looked_up
        verdict = _roles_owner_authored(table, row)
        if verdict is not None:
            return verdict
        return False if sender_id else None
    return None


def _written_by_owner_door(conn: Optional[Any], table: str, row: Dict[str, Any]) -> bool:
    """False when a non-owner door wrote this message row (features/provenance/writer_class.py).

    Reads the row's own ``writer_class`` when it carries one; list specs do not
    select the column, so otherwise it is looked up by record id. No column, no
    row, or no connection is the legacy answer: True.
    """
    from ..features.provenance.writer_class import is_owner_writer

    if "writer_class" in row:
        return is_owner_writer(row.get("writer_class"))
    record_id = str(row.get("record_id") or row.get("message_id") or "")
    if conn is None or not record_id or table not in _MESSAGE_TABLES:
        return True
    try:
        found = conn.execute(f"SELECT writer_class FROM {table} WHERE message_id = ?", (record_id,)).fetchone()
    except Exception:  # noqa: BLE001 — a schema that predates the column, or no such table
        return True
    return found is None or is_owner_writer(found[0])


def _record_owner_authored(
    conn: Any,
    record_id: str,
    cache: Optional[Dict[str, Optional[bool]]] = None,
) -> Optional[bool]:
    """Authorship by record_id for message-backed items (vector/recent lanes).
    None = not a message row (stat/fact/dossier/journal items are exempt)."""
    if not record_id or conn is None:
        return None
    if cache is not None and record_id in cache:
        return cache[record_id]
    verdict: Optional[bool] = None
    try:
        from ..features.provenance.writer_class import is_owner_writer

        row = None
        try:
            row = conn.execute(
                "SELECT is_from_self, sender_id, writer_class FROM conversation_messages WHERE message_id = ?",
                (record_id,),
            ).fetchone()
        except Exception:  # noqa: BLE001 — a schema that predates the column, or no such table
            try:
                row = conn.execute(
                    "SELECT is_from_self, sender_id, NULL FROM conversation_messages WHERE message_id = ?",
                    (record_id,),
                ).fetchone()
            except Exception:  # noqa: BLE001 — a node with no messenger data has no such table
                row = None
        if row is not None:
            verdict = (row[0] in (1, True, "1") or str(row[1] or "").lower() == "self") and is_owner_writer(row[2])
        else:
            # writer_class: a 'human' row a grantee or an app wrote is not the
            # owner's speech (features/provenance/writer_class.py).
            try:
                row = conn.execute(
                    "SELECT sender_type, writer_class FROM ai_chat_messages WHERE message_id = ?",
                    (record_id,),
                ).fetchone()
            except Exception:  # noqa: BLE001 — a schema that predates the column
                row = conn.execute(
                    "SELECT sender_type, NULL FROM ai_chat_messages WHERE message_id = ?",
                    (record_id,),
                ).fetchone()
            if row is not None:
                verdict = str(row[0] or "").lower() in ("human", "user") and is_owner_writer(row[1])
    except Exception:
        verdict = None
    if cache is not None:
        cache[record_id] = verdict
    return verdict


def _activity_highlight_text(
    conn: Any,
    event_id: str,
    row: Dict[str, Any],
    cache: Optional[Dict[str, str]] = None,
) -> str:
    """The engaged (Annotate-grade) highlight span for an activity_events row.

    IMB9 / P2.1: a browser_highlight row's needle lives in
    ``metadata_json.highlight`` (mirrored onto the ``content`` column by the
    mapper), but the canonical list adapter selects only title/url — so the row
    handed to retrieval has neither. Look them up by event_id and, ONLY when the
    row is engaged (roles.is_engaged), return the span. The page-author text
    (``page_excerpt``) is deliberately never read here — that is exposure poison
    ("cast-iron cookware is strictly superior"), not the owner's takeaway.

    Returns "" for non-engaged rows, missing rows, or rows with no span."""
    if not event_id or conn is None:
        return ""
    if cache is not None and event_id in cache:
        return cache[event_id]
    span = ""
    try:
        db_row = conn.execute(
            "SELECT activity_type, content, metadata_json FROM activity_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
    except Exception:
        db_row = None
    if db_row is not None:
        activity_type, content_col, metadata_json = db_row[0], db_row[1], db_row[2]
        probe = {
            "activity_type": activity_type,
            "metadata_json": metadata_json,
        }
        try:
            from ..features.provenance.roles import is_engaged

            engaged = is_engaged(probe)
        except Exception:
            engaged = False
        if engaged:
            meta = metadata_json
            if isinstance(meta, str):
                try:
                    import json as _json

                    meta = _json.loads(meta)
                except (ValueError, TypeError):
                    meta = {}
            if isinstance(meta, dict):
                span = str(meta.get("highlight") or "").strip()
            if not span:
                span = str(content_col or "").strip()
    if cache is not None:
        cache[event_id] = span
    return span


def _owner_rank(verdict: Optional[bool]) -> int:
    """Stable-sort key for owner-first re-ranking: authored → exempt → other."""
    if verdict is True:
        return 0
    if verdict is None:
        return 1
    return 2


def _sender_display(
    conn: Optional[Any],
    sender_id: str,
    cache: Dict[str, str],
) -> str:
    """Display name for a conversation sender_id via contact_identifiers, or
    the sender_id itself when unresolvable (contract: '[Bram Holloway] …' or
    sender_id fallback)."""
    if sender_id in cache:
        return cache[sender_id]
    name = ""
    if conn is not None:
        try:
            row = conn.execute(
                """SELECT c.display_name FROM contact_identifiers ci
                   JOIN contacts c ON c.contact_id = ci.contact_id
                   WHERE ci.identifier = ? AND c.display_name IS NOT NULL LIMIT 1""",
                (sender_id,),
            ).fetchone()
            name = str(row[0]).strip() if row and row[0] else ""
        except Exception:
            name = ""
    cache[sender_id] = name or sender_id
    return cache[sender_id]


def _plural_token_variants(tokens: List[str]) -> List[str]:
    """Tokens plus naive singular variants ('hobbies'→'hobby', 'interests'→
    'interest') so terse fact predicates meet plural query nouns."""
    out = list(tokens)
    for token in tokens:
        if token.endswith("ies") and len(token) > 4:
            variant = token[:-3] + "y"
        elif token.endswith("s") and not token.endswith("ss") and len(token) > 3:
            variant = token[:-1]
        else:
            continue
        if variant not in out:
            out.append(variant)
    return out


def _stat_like(entry: Dict[str, Any]) -> bool:
    return (
        str(entry.get("object_type") or "") == "stat_insight"
        or str(entry.get("fact_id") or "").startswith("stat:")
    )


def _entry_ledger(entry: Dict[str, Any]) -> str:
    """The stat entry's ledger tag. The exposure marker rides on two channels: a
    top-level payload key ({"ledger": "exposure"}) and — for facts minted by the
    live StatsEngine.promote_insights path, where the definition payload is
    merged into the insight summary (stats/insights.py _summary_with_payload) —
    nested under stat_summary. Both must be read."""
    ledger = entry.get("ledger")
    if not ledger:
        summary = entry.get("stat_summary")
        if isinstance(summary, dict):
            ledger = summary.get("ledger")
    return str(ledger or "").strip().lower()


def _suppress_exposure_ledger_entries(
    entries: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """P1.5: drop exposure-ledger stats (ledger=='exposure', e.g.
    'activity.visits.by_title') from ANY query when the owner has turned the
    exposure profile off (exposure_profile_visible=False). Unlike the
    first-person preference, this is intent-independent — the owner opted out of
    the whole exposure surface. Non-stat entries pass through untouched."""
    return [
        entry
        for entry in entries
        if not (_stat_like(entry) and _entry_ledger(entry) == "exposure")
    ]


def _apply_first_person_stat_preference(
    entries: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Contract 5 stat selection for first-person asks ("how many messages have
    I sent"): drop exposure-ledger stats ({"ledger": "exposure"}) and drop a
    volume family shadowed by its authored '.sent' twin for the same group
    ('messages.volume.by_thread' loses to 'messages.volume.sent.by_thread').
    Non-stat entries pass through untouched."""

    shadowed = set()
    for entry in entries:
        family = str(entry.get("record_id") or "")
        if _stat_like(entry) and ".sent" in family:
            shadowed.add((family.replace(".sent", ""), str(entry.get("group_key") or "")))
    out: List[Dict[str, Any]] = []
    for entry in entries:
        if _stat_like(entry):
            if _entry_ledger(entry) == "exposure":
                continue  # exposure ledger never answers a first-person "I" ask
            family = str(entry.get("record_id") or "")
            if ".sent" not in family and (
                family,
                str(entry.get("group_key") or ""),
            ) in shadowed:
                continue
        out.append(entry)
    return out


def _sqlite_main_path(conn) -> str:
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            if row[1] == "main":
                import os as _os

                return _os.path.realpath(str(row[2] or ""))
    except Exception:
        pass
    return ""


def _bundle_is_global_db(adapters: AdapterBundle) -> bool:
    """True when this query's adapter bundle targets the same database as the
    global singleton — i.e. the global-connection layers (vector search, topic
    clusters) actually describe THIS query's data. On mismatch (seeded eval
    corpora, multi-db verification) those layers must not contribute: they
    would silently serve another database's content."""
    bundle_conn = getattr(adapters.signal, "_conn", None)
    if bundle_conn is None:
        return True  # non-sqlite/fake bundles: nothing to compare
    try:
        from ..core.state import get_db_connection

        global_conn = get_db_connection()
    except Exception:
        return True
    if global_conn is None:
        return True
    bundle_path = _sqlite_main_path(bundle_conn)
    global_path = _sqlite_main_path(global_conn)
    if not bundle_path or not global_path:
        return True
    return bundle_path == global_path


def resolve_retrieval_source_ids(
    manifest: ScopeResolutionManifest,
    installed_source_ids: Optional[List[str]] = None,
) -> List[str]:
    from ..sources.definitions import CANONICAL_ADDRESS_BOOK_SOURCE_ID

    ids = [str(s).strip() for s in (manifest.default_source_ids or []) if str(s).strip()]
    if not ids and manifest.default_source_id:
        ids = [str(manifest.default_source_id)]
    if not installed_source_ids:
        return ids
    installed = {str(s).strip() for s in installed_source_ids if str(s).strip()}
    if not installed:
        return ids
    filtered = [sid for sid in ids if sid in installed]
    # Derived address-book rows are not runtime-installed connectors. When the
    # scope's manifest includes them, keep them even if only a demo/connector
    # contact source is installed — otherwise live contacts:resolve returns
    # empty while contact_identifiers still hold the needles (C7/C14).
    if (
        CANONICAL_ADDRESS_BOOK_SOURCE_ID in ids
        and CANONICAL_ADDRESS_BOOK_SOURCE_ID not in filtered
    ):
        filtered.append(CANONICAL_ADDRESS_BOOK_SOURCE_ID)
    if filtered:
        return filtered
    logger.debug(
        "No installed sources intersect manifest for scope=%s; using manifest defaults",
        manifest.scope_id,
    )
    return ids


def _resolve_source_ids(
    manifest: ScopeResolutionManifest,
    installed_source_ids: Optional[List[str]] = None,
) -> List[str]:
    return resolve_retrieval_source_ids(manifest, installed_source_ids)


def _parse_instant(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _parse_row_timestamp(row: Dict[str, Any]) -> Optional[datetime]:
    for field in ("event_at", "ts", "occurred_at", "created_at"):
        ts = _parse_instant(row.get(field))
        if ts is not None:
            return ts
    return None


def _activity_in_window(items, time_range):
    """Strict event evidence: extraction/validity time never qualifies an activity."""
    if not time_range:
        return items
    start, end = map(_parse_instant, time_range)
    if start is None or end is None:
        return []
    kept = []
    for item in items:
        ts = _parse_instant(item.get("event_at") or item.get("occurred_at") or item.get("ts"))
        if ts is not None and start <= ts <= end:
            kept.append({**item, "event_at": ts.astimezone(start.tzinfo).isoformat(), "in_time_window": True, "temporal_status": "in_window"})
    return sorted(kept, key=lambda i: _parse_instant(i.get("event_at") or i.get("occurred_at") or i.get("ts")), reverse=True)


def _index_clock_specs(conn):
    """Canonical clocks for indexed source records; missing optional tables are OK."""
    specs = {}
    for kind, table, key, clock in (
        ("journal_entry", "journal_entries", "entry_id", "entry_at"),
        ("ai_chat_message", "ai_chat_messages", "message_id", "event_at"),
        ("conversation_message", "conversation_messages", "message_id", "event_at"),
    ):
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if {key, clock} <= columns:
            expression = "COALESCE(NULLIF(starts_at, ''), entry_at)" if kind == "journal_entry" and "starts_at" in columns else clock
            specs[kind] = (table, key, expression)
    return specs


def _restore_index_event_clocks(items, conn):
    """An indexed source's submission time must not replace its canonical date."""
    if conn is None:
        return items
    specs = _index_clock_specs(conn)
    out = []
    for item in items:
        spec = specs.get(item.get("record_type"))
        if spec:
            table, key, clock = spec
            row = conn.execute(f"SELECT {clock} FROM {table} WHERE {key} = ?", (item.get("record_id"),)).fetchone()
            item = {**item, "event_at": row[0] if row else None, "event_time_basis": "canonical_source"}
        out.append(item)
    return out


def _hydrate_owner_index_previews(items, conn, *, disclosure_tier):
    """Give the owner's own answer the source's own text in place of the index's preview.

    The preview index is a discovery aid; its 180-character prefix is not a
    sufficient account of a journal event or a conversation. The owner's ruling
    of 14 Oct 2026: his own questions see the full text, never the copy redacted
    for recipients, so this reads `content`, not `content_disclosure`. Below the
    owner's tier nothing changes: no expansion, the index preview stays. Keep a
    bounded excerpt and explicitly label any cut before the client's own writer
    budget. One read per table for the whole list, not one per item.
    """
    if disclosure_tier != "owner_raw" or conn is None or not items:
        return items
    specs = _index_clock_specs(conn)
    available = {kind: (table, key) for kind, (table, key, _) in specs.items()
                 if "content" in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}}
    wanted: Dict[str, Set[str]] = {}
    for item in items:
        if item.get("record_type") in available and item.get("record_id") is not None:
            wanted.setdefault(item["record_type"], set()).add(str(item["record_id"]))
    texts: Dict[Tuple[str, str], str] = {}
    for kind, ids in wanted.items():
        table, key = available[kind]
        ordered = sorted(ids)
        for start in range(0, len(ordered), 500):
            chunk = ordered[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            for record_id, content in conn.execute(
                f"SELECT {key}, content FROM {table} WHERE {key} IN ({marks})", chunk
            ):
                texts[(kind, str(record_id))] = str(content or "").strip()
    out = []
    for item in items:
        text = texts.get((item.get("record_type"), str(item.get("record_id"))), "")
        if text:
            item = {**item, "summary_text": text[:6000] + ("… [truncated]" if len(text) > 6000 else ""),
                    "topic": text[:120], "text_basis": "canonical_source",
                    "text_truncated": len(text) > 6000}
        out.append(item)
    return out


def _fact_source_event_at(conn, fact):
    # Called only after fact disclosure checks, for owner-authorized activity recall.
    # Never substitute valid_from/created_at (belief/extraction clocks).
    tables = {"journal_entries": ("entry_id", "entry_at"),
              "conversation_messages": ("message_id", "event_at"),
              "ai_chat_messages": ("message_id", "event_at"),
              "browser_events": ("event_id", "event_at")}
    dates = []
    for ref in fact.get("source_refs") or []:
        if not isinstance(ref, dict) or ref.get("table") not in tables:
            continue
        key, clock = tables[ref["table"]]
        try:
            if ref["table"] == "journal_entries":
                columns = {row[1] for row in conn.execute("PRAGMA table_info(journal_entries)")}
                if "starts_at" in columns:
                    clock = "COALESCE(NULLIF(starts_at, ''), entry_at)"
            row = conn.execute(f'SELECT {clock} FROM {ref["table"]} WHERE {key} = ?', (ref.get("record_id"),)).fetchone()
            ts = _parse_instant(row[0]) if row else None
            if ts is not None:
                dates.append(ts)
        except Exception:
            continue
    return max(dates).isoformat() if dates else None


def _prefer_time_window(
    items: List[Dict[str, Any]],
    time_range: Optional[Tuple[str, str]],
) -> List[Dict[str, Any]]:
    """Keep the items inside the plan's time window when any exist.

    Soft fallback, mirroring the vector lane's unscoped retry: a time-scoped
    ask over a lane with nothing in-window degrades to dated-but-out-of-window
    evidence rather than an empty lane — but every returned item is annotated
    with `in_time_window` so synthesis can say "nothing from yesterday; most
    recent instead" rather than passing off stale items as in-range. Undated
    items count as out-of-window: they cannot evidence a date-scoped claim.
    """
    if not time_range or not items:
        return items
    start = _parse_instant(time_range[0])
    end = _parse_instant(time_range[1])
    if start is None or end is None:
        return items
    in_window: List[Dict[str, Any]] = []
    for item in items:
        ts = _parse_row_timestamp(item)
        if ts is not None and start <= ts <= end:
            in_window.append(item)
    if in_window:
        for item in in_window:
            item["in_time_window"] = True
        return in_window
    for item in items:
        item["in_time_window"] = False
    return items


def _label_time_windows(
    items: List[Dict[str, Any]],
    windows: Optional[List[Tuple[str, str]]],
) -> int:
    """Stamp each item with WHICH of a differenced ask's two windows it fell in.

    Returns the number of items labelled. Without this, "what changed between last week
    and this week" retrieves the union span and hands synthesis one undifferentiated
    pile — the model then has to infer the split from per-item timestamps, which is the
    same inference that produced "nothing from 2026-07-16" claims about indexed data.

    The labels are the closed set `baseline` / `current` (earlier / later), never the
    owner's phrasing, so they are safe on anything that leaves the node. Items dated
    into the gap between the windows, and undated items, are left unlabelled: they
    evidence neither side.
    Where the windows nest or overlap, an item in the shared span takes the narrower
    window's label, so the wider label means "the wider window outside the narrower one".
    """
    if not windows or len(windows) < 2 or not items:
        return 0
    from .planner import WINDOW_BASELINE, WINDOW_CURRENT

    bounds = []
    for label, (raw_start, raw_end) in zip((WINDOW_BASELINE, WINDOW_CURRENT), windows):
        start, end = _parse_instant(raw_start), _parse_instant(raw_end)
        if start is None or end is None:
            return 0
        bounds.append((label, start, end))
    # Narrower window first. When one window contains (or overlaps) the other, an item in
    # the shared span belongs to the more specific one: for "yesterday vs this week",
    # testing the wider window first labelled yesterday's items `baseline` and never
    # assigned `current` at all. Ties keep the closed-set order.
    bounds.sort(key=lambda b: b[2] - b[1])
    labelled = 0
    for item in items:
        ts = _parse_row_timestamp(item)
        if ts is None:
            continue
        for label, start, end in bounds:
            if start <= ts <= end:
                item["time_window_label"] = label
                labelled += 1
                break
    return labelled


def _apply_filter_manifest_rows(
    rows: List[Dict[str, Any]],
    filter_manifest: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    if not filter_manifest:
        return rows
    window = filter_manifest.get("rolling_window") or {}
    days = int(window.get("days") or 0)
    if days <= 0:
        return rows
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    kept: List[Dict[str, Any]] = []
    for row in rows:
        ts = _parse_row_timestamp(row)
        if ts is None or ts >= cutoff:
            kept.append(row)
    return kept


def _goal_relevance(goal_text: str, query_text: str) -> float:
    text = str(goal_text or "").strip()
    if not text:
        return 0.0
    tokens = _query_tokens(query_text)
    if not tokens:
        return _GOAL_SUMMARY_BOOST
    blob = text.lower()
    overlap = sum(1 for token in tokens if token in blob)
    if overlap == 0:
        return 0.72
    return min(1.0, 0.75 + overlap / len(tokens) * 0.25)


def _load_user_goal_summaries(
    query_text: str,
    *,
    source_ids: Optional[List[str]] = None,
    limit: int = _SUMMARY_ITEM_CAP,
    conn: Optional[Any] = None,
    time_range: Optional[Tuple[str, str]] = None,
    goal_intent: bool = False,
) -> List[Dict[str, Any]]:
    """Q1: `goal_intent` lets a caller assert the ask is ABOUT goals when the words do
    not say so. "What did I say I'd do last week, and did I actually do it?" contains no
    member of `_EXTRA_SURFACE_TERMS`, so on the token gate below it loaded no goals at
    all — the commitment question could not see the commitments. The flag is passed, not
    added to the surface lexicon, because the lexicon also drives routing and "said i'd"
    is not a surface.
    """
    try:
        # Prefer the query's own connection (multi-db verification, seeded evals);
        # the global singleton may point at a different database.
        if conn is None:
            from ..core.state import get_db_connection

            conn = get_db_connection()
        if conn is None:
            return []
        params: List[Any] = []
        # event_at is the source message's time from the unified timeline
        # (user_goals.record_id = message_id); created_at is only ingest time.
        # Without a date field goals can never answer "yesterday's goals" and
        # dodge recency decay entirely.
        select = (
            "SELECT g.goal_id, g.record_id, g.source_id, g.goal_text, g.created_at,"
            " (SELECT MAX(t.event_at) FROM timeline t WHERE t.record_id = g.record_id)"
            " FROM user_goals g"
        )
        where = ""
        if source_ids:
            placeholders = ",".join("?" for _ in source_ids)
            where = f" WHERE g.source_id IN ({placeholders})"
            params.extend(source_ids)
        tail = " ORDER BY g.created_at DESC LIMIT ?"
        params.append(max(limit * 3, 50))
        try:
            rows = conn.execute(select + where + tail, tuple(params)).fetchall()
        except Exception:
            # Databases predating the timeline projection: dated by ingest only.
            rows = [
                (*row, None)
                for row in conn.execute(
                    "SELECT goal_id, record_id, source_id, goal_text, created_at"
                    " FROM user_goals" + where.replace("g.", "") + tail.replace("g.", ""),
                    tuple(params),
                ).fetchall()
            ]
        from ..features.derivation.goal_evidence import goal_sources
        canonical_goals = {r["goal_id"]: r for r in goal_sources(conn, goal_ids=[r[0] for r in rows])}
        items: List[Dict[str, Any]] = []
        tokens = _query_tokens(query_text)
        query_lower = (query_text or "").lower()
        goal_intent = goal_intent or any(term in query_lower for term in _EXTRA_SURFACE_TERMS)
        seen_texts: set = set()
        for goal_id, record_id, source_id, goal_text, created_at, event_at in rows:
            canonical = canonical_goals.get(str(goal_id))
            if canonical:
                event_at = canonical["event_at"]
            text = str(goal_text or "").strip()
            if not text:
                continue
            key = text.lower()
            if key in seen_texts:
                continue
            # Overlap is read through `_token_variants`, so an inflection of a word the
            # goal holds still reaches it: "what I WORKED on this week" must find the
            # goal that says "working on", exactly as "what did I WORK on" does. Found by
            # the transform-invariance family (2026-09-05): "Write a haiku about what I
            # worked on this week" lost the goal its plain control retrieved, with no
            # veto anywhere — the surface-form test below was the whole loss. Variants
            # of a fabricated word are fabricated words, so absence honesty is untouched.
            token_match = bool(tokens) and any(
                variant in key for token in tokens for variant in _token_variants(token)
            )
            # A goal rides on token overlap OR on explicit goal intent ("what are
            # my goals") — never as unconditional filler.
            if tokens and not token_match and not goal_intent:
                continue
            seen_texts.add(key)
            items.append(
                {
                    "topic": text,
                    "summary_text": text,
                    "goal_id": goal_id,
                    "record_id": record_id,
                    "source_id": source_id,
                    "dimension": "work",
                    "event_at": event_at,
                    "event_time_basis": "canonical_source" if canonical else "timeline_unverified",
                    "owner_authored": canonical["owner_authored"] if canonical else None,
                    "created_at": created_at,
                    "relevance_score": round(_goal_relevance(text, query_text), 4),
                    "retrieval_source": "user_goal",
                }
            )
        items = _prefer_time_window(items, time_range)
        items.sort(key=lambda item: float(item.get("relevance_score") or 0.0), reverse=True)
        return items[:limit]
    except Exception as exc:
        _note_lane_fault("goals", exc)
        logger.debug("user_goals load skipped: %s", exc)
        return []


def _canonical_table_absent(adapters: AdapterBundle, table: str) -> bool:
    """Has this node never created the canonical table a manifest declares?

    A canonical table is created by the writer that first lands a row in it, so on a
    first-run install a scope can declare a table that does not exist yet: a standard
    init produces 77 tables and ``conversation_messages`` is not among them. Reading it
    anyway raised ``no such table`` out of ``stores.py`` and 500'd the owner's first
    question. A declared-but-uncreated store is an EMPTY store, not a fault, and the
    empty-cause taxonomy already has the words for that.

    Deliberately narrow in both directions. ``True`` only when ``sqlite_master`` was read
    and the table was positively not in it — this is not a ``try/except`` wrapped around
    the read, so a disk error, a locked database or a malformed row still reaches the
    caller as the failure it is. ``False`` whenever existence cannot be established (a
    non-SQLite adapter, an unreadable catalog), because an unknown must not silently
    disable a lane — the mirror of the rule ``_scope_supply_state`` states for diagnoses.
    """
    conn = getattr(adapters.canonical, "_conn", None)
    if conn is None or not _SAFE_TABLE_RE.match(str(table or "")):
        return False
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
            (table,),
        ).fetchone()
    except Exception as exc:  # noqa: BLE001 — a catalog we cannot read is not an absence
        logger.debug("canonical table existence probe skipped for %s: %s", table, exc)
        return False
    return row is None


#: Rows returned per canonical table on a raw read. Fetched as CAP + 1 so that
#: truncation is a FACT rather than an inference: getting CAP + 1 back proves more
#: rows exist, where getting exactly CAP is ambiguous — a table with exactly that
#: many rows is indistinguishable from one that was cut off.
#:
#: Measured 2026-08-25: a scheduled report stated that something had not happened,
#: when the evidence that it had was one row past the cap. The query returned
#: exactly CAP rows and the model read that as a fact about the world. Nothing in
#: the response said the result had been cut off, so no consumer — model, ledger or
#: human — could tell an absence from a truncation. That is what
#: `public_result.truncated` now says.
CANONICAL_ROW_CAP = 100


def _list_canonical_rows(
    adapters: AdapterBundle,
    table: str,
    *,
    source_ids: List[str],
    limit: int = 100,
    disclosure_tier: str = "owner_raw",
    contains: Optional[List[str]] = None,
    record_ids: Optional[List[str]] = None,
    time_range: Optional[Tuple[str, str]] = None,
    spread: bool = False,
) -> List[Dict[str, Any]]:
    # A table this node has never created holds no rows — the one funnel every
    # canonical lane goes through (scope routes, the entity-thread lane, the
    # employer heuristic) so no future lane can reach around the probe.
    if _canonical_table_absent(adapters, table):
        return []
    if time_range:
        return _list_canonical_rows_in_window(
            adapters, table, source_ids=source_ids, limit=limit,
            disclosure_tier=disclosure_tier, contains=contains,
            time_range=time_range, spread=spread,
        )
    # `record_ids` narrows the DISCLOSED page to named rows. It is a filter on the
    # same tiered query, not a lookup: an adapter that predates it serves the plain
    # page and the caller still intersects by id, so the worst case is a wider
    # scan, never an undisclosed row.
    id_kwargs: Dict[str, Any] = {"record_ids": list(record_ids)} if record_ids is not None else {}
    # canonical.list() already applies the disclosure tier (SQL adapters via the
    # per-table _disclosure spec; in-memory fake via apply_disclosure_tier_to_rows), so the
    # rows returned here are ALREADY disclosed to `disclosure_tier`. Re-applying the swap
    # would over-redact: SQL-disclosed rows arrive as redacted text with no disclosure
    # column, which the swap mistakes for pending raw and overwrites with the placeholder.
    rows: List[Dict[str, Any]] = []
    seen: set[str] = set()
    candidates = source_ids or [None]
    for source_id in candidates:
        try:
            page = adapters.canonical.list(
                table,
                limit=limit,
                offset=0,
                source_id=source_id,
                disclosure_tier=disclosure_tier,
                contains=contains,
                **id_kwargs,
            )
        except TypeError:
            try:
                page = adapters.canonical.list(
                    table,
                    limit=limit,
                    offset=0,
                    source_id=source_id,
                    disclosure_tier=disclosure_tier,
                    contains=contains,
                )
            except TypeError:
                # Adapter predates the contains filter — fall back to a plain page.
                page = adapters.canonical.list(
                    table,
                    limit=limit,
                    offset=0,
                    source_id=source_id,
                    disclosure_tier=disclosure_tier,
                )
        for row in page.items:
            record_id = str(row.get("record_id") or row.get("message_id") or "")
            # contact_identifiers rows share record_id (= contact_id) across
            # distinct identifiers — the identifier is part of the row identity.
            key = (record_id + "|" + str(row.get("identifier") or "")) if record_id else str(row)
            if key in seen:
                continue
            seen.add(key)
            item = dict(row)
            item.setdefault("_table", table)
            rows.append(item)
    # Global recency: each source's page is already newest-first, but sources
    # are concatenated in manifest order — without a merge sort the first
    # source's (often demo-fixture) rows outrank every real source's newest.
    def _ts(row: Dict[str, Any]) -> str:
        return str(row.get("event_at") or row.get("starts_at") or row.get("entry_at") or "")

    if any(_ts(r) for r in rows):
        rows.sort(key=_ts, reverse=True)
    return rows[:limit]


#: Newest rows read per source when a window is BROWSED (no subject to match). The page
#: handed back is `limit`; this is how far back inside the window the sample can reach.
_WINDOW_SCAN_LIMIT = 400


def _spread_sample(rows: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    """`limit` rows at even steps through `rows`, first and last included.

    A browsed window is "what happened then", and the newest `limit` rows of a busy day
    are its last hour. Rows arrive newest first, so even steps through them are even
    steps through the activity (a busy hour still gets more of the sample than a quiet one).
    """
    if limit <= 0 or len(rows) <= limit:
        return rows
    if limit == 1:
        return rows[:1]
    step = (len(rows) - 1) / (limit - 1)
    return [rows[round(index * step)] for index in range(limit)]


def _list_canonical_rows_in_window(
    adapters: AdapterBundle,
    table: str,
    *,
    source_ids: List[str],
    limit: int,
    disclosure_tier: str,
    contains: Optional[List[str]],
    time_range: Tuple[str, str],
    spread: bool,
) -> List[Dict[str, Any]]:
    """The disclosed page, restricted to rows whose own clock is inside `time_range`.

    The window goes to the adapter, so it is applied BEFORE the page limit. Applied after
    (the only place it used to be applied) the page was the newest `limit` matches in the
    whole store, and a window older than those matched nothing.

    An adapter that cannot take a window returns nothing here rather than an unwindowed
    page passed off as a windowed one; the caller then falls back to the ordinary fetch.
    """
    rows: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for source_id in source_ids or [None]:
        try:
            page = adapters.canonical.list(
                table,
                limit=_WINDOW_SCAN_LIMIT if spread else limit,
                offset=0,
                source_id=source_id,
                disclosure_tier=disclosure_tier,
                contains=contains,
                event_after=time_range[0],
                event_before=time_range[1],
            )
        except TypeError:
            return []
        for row in page.items:
            record_id = str(row.get("record_id") or row.get("message_id") or "")
            key = (record_id + "|" + str(row.get("identifier") or "")) if record_id else str(row)
            if key in seen:
                continue
            seen.add(key)
            item = dict(row)
            item.setdefault("_table", table)
            rows.append(item)

    def _ts(row: Dict[str, Any]) -> float:
        stamp = _parse_row_timestamp(row)
        return stamp.timestamp() if stamp is not None else float("-inf")

    rows.sort(key=_ts, reverse=True)
    return _spread_sample(rows, limit) if spread else rows[:limit]


def _row_summary_text(table: str, row: Dict[str, Any], *, scope_id: str = "") -> str:
    import json as _json

    if table == "profile_records":
        parts = [row.get("record_type"), row.get("title"), row.get("organization"), row.get("description")]
        return " — ".join(str(p).strip() for p in parts if p)
    if table == "calendar_events":
        if scope_id == "availability:read":
            # Read the real is_busy column (B6) — not metadata_json, which the
            # Google Calendar lane doesn't even populate with is_busy.
            is_busy = row.get("is_busy")
            busy = True if is_busy is None else bool(is_busy)
            label = "open window" if not busy else "busy block"
            return f"{label} {row.get('starts_at')} — {row.get('ends_at')}"
        title = str(row.get("title") or "").strip()
        human_date = _human_date_from_iso(str(row.get("starts_at") or ""))
        parts = [title]
        if human_date:
            parts.append(human_date)
        parts.append(f"{row.get('starts_at')} — {row.get('ends_at')}")
        return " ".join(p for p in parts if p).strip()
    if table == "contacts":
        return str(row.get("display_name") or "")
    if table == "contact_identifiers":
        return f"{row.get('identifier_type')}: {row.get('identifier')}"
    if table == "financial_transactions":
        return " — ".join(
            str(row.get(field) or "")
            for field in ("description", "category", "amount", "account")
            if row.get(field)
        )
    if table == "location_events":
        # `event_at` is the column this table actually has, and it is populated
        # on every row. Reading `occurred_at`/`starts_at` — neither of which
        # exists here — meant every location item reached synthesis undated,
        # silently, because a missing key is just an empty part.
        parts = [
            str(row.get(field) or "")
            for field in ("place_name", "city", "event_type")
            if row.get(field)
        ]
        human_date = _human_date_from_iso(
            str(row.get("event_at") or row.get("occurred_at") or row.get("starts_at") or "")
        )
        if human_date:
            parts.append(human_date)
        return " — ".join(parts)
    if table == "journal_entries":
        parts = [str(row.get(field) or "") for field in ("content", "mood_tag", "category", "people", "place_name") if row.get(field)]
        human_date = _human_date_from_iso(str(row.get("entry_at") or ""))
        if human_date:
            parts.append(human_date)
        meta = row.get("metadata_json")
        if isinstance(meta, str):
            try:
                import json as _json

                meta = _json.loads(meta)
            except _json.JSONDecodeError:
                meta = {}
        if isinstance(meta, dict):
            ends_at = str(row.get("ends_at") or meta.get("ends_at") or "").strip()
            if ends_at and row.get("entry_at"):
                parts.insert(0, f"{row.get('entry_at')} — {ends_at}")
            duration = meta.get("duration_minutes")
            if duration:
                parts.append(f"{duration} min")
        return " — ".join(parts)
    return " ".join(
        str(row.get(field) or "")
        for field in ("title", "description", "content", "place_name", "display_name")
        if row.get(field)
    ).strip()


def _redact_row_for_scope(scope_id: str, table: str, row: Dict[str, Any]) -> Dict[str, Any]:
    import json as _json

    if scope_id != "availability:read":
        return row
    out = dict(row)
    out.pop("title", None)
    meta = out.get("metadata_json")
    if isinstance(meta, dict):
        meta = {k: v for k, v in meta.items() if k not in ("attendees",)}
    elif isinstance(meta, str):
        try:
            parsed = _json.loads(meta)
            parsed.pop("attendees", None)
            meta = parsed
        except _json.JSONDecodeError:
            pass
    out["metadata_json"] = meta
    out.pop("content", None)
    return out


def _canonical_relevance(text: str, query_text: str) -> float:
    tokens = _query_tokens(query_text)
    blob = text.lower()
    if not tokens:
        return 0.55
    overlap = sum(1 for token in tokens if token in blob)
    if overlap == 0:
        return 0.35
    return min(1.0, 0.6 + overlap / len(tokens) * 0.4)


def _route_canonical_rows(
    adapters: AdapterBundle,
    table: str,
    *,
    manifest: ScopeResolutionManifest,
    query_text: str,
    source_ids: List[str],
    limit: int,
    disclosure_tier: str,
    rare_query_tokens: Optional[List[str]] = None,
    rare_query_token_groups: Optional[List[Dict[str, int]]] = None,
    browse_fallback: bool = False,
    time_range: Optional[Tuple[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Router: content tokens must MATCH rows (full-table SQL filter); a query
    that only names the surface (or has no tokens) BROWSES recent rows; a
    specific ask that matches nothing contributes nothing — no unfiltered
    fallback page. Fabricated topics must come back empty.

    browse_fallback=True (inference mode) keeps the recency browse even without
    surface intent: the inference packet is derived existence signal, not
    content, and the answerer needs candidates — but the rare-token honesty
    check still applies, so unanswerable specifics stay empty."""
    if table in ("entities", "entity_edges"):
        from .graph_rows import graph_rows

        return graph_rows(
            getattr(adapters.signal, "_conn", None), table, query_text,
            limit=limit, disclosure_tier=disclosure_tier,
        )
    if time_range:
        windowed = _route_canonical_rows_in_window(
            adapters, table, query_text=query_text, source_ids=source_ids,
            limit=limit, disclosure_tier=disclosure_tier, time_range=time_range,
        )
        if windowed:
            return windowed
        # Nothing inside the window: everything below is the ordinary fetch, unchanged,
        # and `_prefer_time_window` flags what it returns as out of window.
    query_lower = (query_text or "").lower()
    tokens = _query_tokens(query_text)
    residual = _residual_content_tokens(tokens, tables=[table])
    date_hints = _iso_date_hints(query_text)

    if not tokens and not date_hints:
        # No query content at all — recency browse.
        return _list_canonical_rows(
            adapters, table, source_ids=source_ids, limit=limit,
            disclosure_tier=disclosure_tier,
        )

    matched: List[Dict[str, Any]] = []
    if residual or date_hints:
        matched = _list_canonical_rows(
            adapters, table, source_ids=source_ids, limit=limit,
            disclosure_tier=disclosure_tier,
            contains=[*residual, *date_hints],
        )
    if matched:
        if table == "calendar_events":
            all_rows = _list_canonical_rows(
                adapters, table, source_ids=source_ids, limit=max(limit, 100),
                disclosure_tier=disclosure_tier,
            )
            matched = _expand_calendar_week_context(matched, all_rows, query_text)
        return matched

    # Identifiers join their contact: "find the contact record for Jessica"
    # must surface Jessica's phone/email rows even though those rows don't
    # contain her name — match contacts by name, then identifiers by contact id.
    if table == "contact_identifiers" and residual:
        contact_rows = _list_canonical_rows(
            adapters, "contacts", source_ids=source_ids, limit=20,
            disclosure_tier=disclosure_tier, contains=residual,
        )
        ids = [str(r.get("record_id") or "") for r in contact_rows if r.get("record_id")]
        if ids:
            # No source filter here: identifier rows carry the provenance of the
            # channel that observed them (imessage/signal/'*'), not the contact's
            # source — the contact itself is already scope-authorized.
            ident_rows = _list_canonical_rows(
                adapters, table, source_ids=[], limit=limit,
                disclosure_tier=disclosure_tier, contains=ids,
            )
            if ident_rows:
                return ident_rows

    # Nothing matched the content tokens. Browse is honest only when the surface
    # itself was asked for AND the ask carried no effectively-absent token
    # (df ≤ 2 — zero, or a porter-stem collision) — a term the corpus does not
    # contain means the specific thing isn't there. Weakly-rare df>2 framing
    # ('spend') and answer-shape words (stoplisted upstream) must not block.
    # Per part of a multi-part request: a term ABSENT from the corpus means only that
    # part's specific thing isn't there. Blocking the browse for the whole table on it
    # would let one part's unanswerable ask silently empty every other part's lane —
    # the same flattening that disabled the fusion gate. Blocked only when every part
    # is blocked; a part carrying no rare tokens is never blocked, so it keeps browse
    # alive on its own.
    if rare_query_token_groups is not None:
        groups = [dict(g) for g in rare_query_token_groups]
    else:
        groups = [
            dict(rare_query_tokens)
            if isinstance(rare_query_tokens, dict)
            else {t: 0 for t in (rare_query_tokens or [])}
        ]

    def _blocks(rare_dfs: Dict[str, int]) -> bool:
        return any(df <= 2 and t in residual for t, df in rare_dfs.items())

    if groups and all(_blocks(group) for group in groups):
        return []
    work_profile = manifest.scope_id == "work_context:read" and table == "profile_records"
    if _surface_intent(table, query_lower) or work_profile or browse_fallback:
        return _list_canonical_rows(
            adapters, table, source_ids=source_ids, limit=limit,
            disclosure_tier=disclosure_tier,
        )
    return []


#: Words for the ACT of conversing. In a dated ask over a message table they say what
#: kind of row is wanted, and every row of the table is that kind: "what did I talk
#: about yesterday" is not a search for rows containing "talk". Measured 19 Nov 2026:
#: that reading returned 3 of the day's 277 rows.
_CONVERSATION_ACT_TOKENS = frozenset(
    {"talk", "talks", "talked", "talking", "chat", "chats", "chatted", "chatting",
     "discuss", "discussed", "discussing", "discussion", "discussions", "ask", "asks",
     "asked", "asking", "say", "says", "said", "saying", "tell", "tells", "told",
     "telling", "mention", "mentions", "mentioned", "speak", "spoke", "spoken",
     "conversation", "conversations", "convo", "convos", "message", "messages",
     "messaged", "messaging", "text", "texts", "texted", "texting", "prompt", "prompts",
     "prompted", "use", "used", "using", "write", "wrote", "written", "session",
     "sessions"}
)


#: The same for the other dated tables: the verb that names what the table records. "What
#: did I browse yesterday" asked `activity_events` for rows containing the word "browse"
#: and got 2 of the day's 393 (measured 19 Nov 2026). Read only by the windowed fetch.
_WINDOW_ACT_TOKENS: Dict[str, frozenset] = {
    "ai_chat_messages": _CONVERSATION_ACT_TOKENS,
    "conversation_messages": _CONVERSATION_ACT_TOKENS,
    "activity_events": frozenset(
        {"browse", "browsed", "browsing", "visit", "visited", "visiting", "read", "reading",
         "watch", "watched", "watching", "look", "looked", "looking", "search", "searched",
         "searching", "open", "opened", "view", "viewed", "see", "saw", "seen", "page", "pages"}
    ),
    "journal_entries": frozenset(
        {"journal", "journaled", "journaling", "write", "wrote", "written", "writing", "log",
         "logged", "note", "noted", "notes", "entry", "entries"}
    ),
    "location_events": frozenset(
        {"go", "went", "gone", "going", "visit", "visited", "travel", "traveled", "travelled", "been"}
    ),
    "calendar_events": frozenset(
        {"meet", "met", "attend", "attended", "scheduled", "have", "had", "happen", "happened"}
    ),
    "financial_transactions": frozenset(
        {"buy", "buying", "spend", "spending", "pay", "paying", "purchased", "order", "ordered"}
    ),
}


def _route_canonical_rows_in_window(
    adapters: AdapterBundle,
    table: str,
    *,
    query_text: str,
    source_ids: List[str],
    limit: int,
    disclosure_tier: str,
    time_range: Tuple[str, str],
) -> List[Dict[str, Any]]:
    """The rows of `table` inside the plan's window that the ask is about.

    Two readings, decided by what is left of the question once its time words are gone:

    * a SUBJECT is left ("the tide gauge", "Claude Code"): rows inside the window that
      match it, newest first. An empty result is returned as empty, and the caller's
      ordinary fetch runs, so a subject that is not in the window is never answered with
      the window's unrelated rows.
    * nothing is left ("what did I talk about yesterday", "what did I browse last
      Friday"): the window IS the question, and a sample across it is returned.

    The time words are removed first because the window already carries them. Left in,
    "last week" asked rows for the word "week" and "last Friday" for the word "friday".
    """
    from .planner import strip_time_phrases

    subject = strip_time_phrases(query_text)
    residual = _residual_content_tokens(_query_tokens(subject), tables=[table])
    acts = _WINDOW_ACT_TOKENS.get(table)
    if acts:
        residual = [token for token in residual if token not in acts]
    if residual:
        return _list_canonical_rows(
            adapters, table, source_ids=source_ids, limit=limit,
            disclosure_tier=disclosure_tier, contains=residual, time_range=time_range,
        )
    return _list_canonical_rows(
        adapters, table, source_ids=source_ids, limit=min(limit, _SUMMARY_ITEM_CAP),
        disclosure_tier=disclosure_tier, time_range=time_range, spread=True,
    )


def _canonical_row_to_item(
    table: str,
    row: Dict[str, Any],
    *,
    manifest: ScopeResolutionManifest,
    query_text: str,
    conn: Optional[Any],
    first_person: bool,
    belief_intent: bool,
    exposure_visible: bool,
    role_cache: Dict[str, Optional[bool]],
    display_cache: Dict[str, str],
    highlight_cache: Dict[str, str],
    retrieval_source: Optional[str] = None,
    disclosure_tier: str = "default_disclosure",
) -> Optional[Dict[str, Any]]:
    """One disclosed canonical row → one summary item, or ``None`` if it may not be shown.

    Extracted from :func:`_load_canonical_summary_items` so that every lane which
    turns a canonical row into an item shares ONE copy of the row-level guards —
    the belief/identity owner-authorship filter, the scope redaction, the
    exposure-profile rule for un-engaged browse rows, and the speaker labelling.
    A second lane with its own transcription of these is a privacy regression
    waiting for the two copies to drift; there is now nothing to drift.

    `retrieval_source` names the contributing lane (default `canonical:<table>`).
    It changes provenance only — never what survives.
    """
    owner: Optional[bool] = None
    if table == "transcript_segments" and belief_intent:
        return None  # overheard captions never answer a first-person belief ask
    if table in _MESSAGE_TABLES:
        owner = _message_row_owner(table, row, conn, role_cache)
        if belief_intent and owner is not True:
            return None  # belief/identity composition: owner-authored only
    clean = _redact_row_for_scope(manifest.scope_id, table, row)
    text = _row_summary_text(table, clean, scope_id=manifest.scope_id)
    # IMB9 / P2.1: an engaged browser row (highlight/star) carries the
    # owner's Annotate-grade span in metadata_json.highlight, which the
    # canonical list adapter never selects — pull it in so the needle
    # ("copper still method") is retrievable. page_excerpt (the page
    # author's words) is deliberately never surfaced by the lookup.
    # A place hit alone answers nothing. `location_events` is a fan-out CHILD of
    # a journal entry, and its whole document is the place name — so "who did I
    # eat with at X?" could only ever come back with the string "X". The parent
    # carries the narrative, `source_record_id` has always pointed at it, and no
    # reader had ever followed it.
    #
    # Gated on the parent's table being in the manifest, and that gate is the
    # whole design. Pulling journal prose into a LOCATION-scoped grant is the
    # exact inverse of the leak this workstream started from — a journal-only
    # grant admitting location evidence — and it would be worse, because the
    # journal is the richer surface.
    if table == "location_events" and "journal_entries" in (manifest.canonical_tables or []):
        parent_id = str(row.get("source_record_id") or "").strip()
        if parent_id:
            parent = conn.execute(
                "SELECT * FROM journal_entries WHERE entry_id=?", (parent_id,)
            ).fetchone()
            if parent is not None:
                parent_row = dict(parent)
                parent_clean = _redact_row_for_scope(
                    manifest.scope_id, "journal_entries", parent_row
                )
                parent_text = _row_summary_text(
                    "journal_entries", parent_clean, scope_id=manifest.scope_id
                )
                if parent_text:
                    text = f"{text} — {parent_text}".strip(" —") if text else parent_text

    if table == "activity_events":
        from ..features.provenance.browser_actor import browser_actor, actor_label, is_browser_record, personal_browser_activity
        actor_row = row
        event_id = str(clean.get("record_id") or clean.get("event_id") or "")
        if conn is not None and "metadata_json" not in actor_row:
            try:
                found = conn.execute("SELECT source_id, metadata_json FROM activity_events WHERE event_id=?", (event_id,)).fetchone()
                if found is not None:
                    actor_row = {**row, "source_id": found[0], "metadata_json": found[1]}
            except Exception:
                pass
        # Who drove the tab is the owner's to see only: below owner_raw every browser row reads exactly as before
        # attribution, so nothing tells a grantee which visits an agent drove (review of topos#195, finding 2).
        if is_browser_record(actor_row) and not personal_browser_activity(actor_row):
            if belief_intent:
                return None  # An agent's or automation's browsing is never the owner's authored belief.
            if disclosure_tier == "owner_raw":
                owner = False
                text = f"[{actor_label(actor_row)}] {text}"

        span = _activity_highlight_text(conn, event_id, clean, highlight_cache)
        if span:
            text = f"{span} — {text}".strip(" —") if text else span
        elif not exposure_visible:
            # P1.5: exposure profile off — a non-engaged browse row is
            # exposure-only (never the owner's expression); it must not
            # answer an interest/identity ask. Engaged rows (span set)
            # are Annotate-grade expression and always survive.
            return None
    if not text:
        return None
    if belief_intent and owner is True and table in _MESSAGE_TABLES and _belief_about_other(text):
        return None  # owner-authored but about a third party — not the owner's belief
    speaker = ""
    if first_person and owner is False:
        if table == "ai_chat_messages":
            speaker = str(row.get("sender_type") or "assistant").strip() or "assistant"
        elif str(disclosure_tier or "") == "owner_raw":
            speaker = _sender_display(
                conn, str(row.get("sender_id") or ""), display_cache
            )
        else:
            # Names are the owner's, on the topic-thread roster's rule (`_thread_participants`):
            # below the owner's tier a counterparty is marked, not named. `_sender_display` reads
            # `contacts.display_name`, a table this row's grant does not cover, and falls back to
            # the raw `sender_id` (a phone number or email address); in a grantee's summary that
            # put the name back in front of a body whose disclosure had masked it.
            speaker = "someone else"
        if speaker:
            text = f"[{speaker}] {text}"
    item = {
        "topic": text[:120],
        "summary_text": text,
        "record_id": clean.get("record_id")
        or clean.get("event_id")
        or clean.get("contact_id")
        or clean.get("message_id")
        or clean.get("segment_id"),
        "source_id": clean.get("source_id"),
        "relevance_score": round(_canonical_relevance(text, query_text), 4),
        "retrieval_source": retrieval_source or f"canonical:{table}",
    }
    if table == "activity_events" and disclosure_tier == "owner_raw" and is_browser_record(actor_row):
        actor = browser_actor(actor_row)
        item["actor_kind"] = actor["kind"]
        item["personal_interest_eligible"] = personal_browser_activity(actor_row)
        if disclosure_tier == "owner_raw":
            item["browser_actor"] = actor
            item["speaker_label"] = actor_label(actor_row)
    # The fan-out link, carried so result assembly can collapse a child against
    # its own parent. Written by ingest since the beginning and read by nothing
    # until now — the same join this workstream opened with.
    if clean.get("source_record_id"):
        item["source_record_id"] = clean.get("source_record_id")
    # B8 / GEN-judged IMB: speaker_label + owner_authored survive inference
    # stripping of topic/summary_text so the generative answer can attribute
    # non-owner evidence without a raw-content side channel.
    if speaker:
        item["speaker_label"] = speaker
    # Per-table event-time column (same keys the recency sort in
    # _list_canonical_rows uses); without it canonical rows can neither
    # decay in fusion nor answer a date-scoped ask.
    for ts_key in ("event_at", "starts_at", "occurred_at", "entry_at"):
        ts_val = clean.get(ts_key) or row.get(ts_key)
        if ts_val:
            item["event_at"] = ts_val
            break
    if owner is not None:
        item["owner_authored"] = owner
    if table in _MESSAGE_TABLES:
        item["speaker_role"] = (
            "owner" if owner is True else
            "assistant" if table == "ai_chat_messages" and str(row.get("sender_type") or "").lower() == "assistant" else
            "non_owner" if owner is False else "unknown"
        )
    if table == "transcript_segments":
        item["actor_role"] = str(clean.get("actor_role") or row.get("actor_role") or "ambient")
        item.setdefault("source_id", clean.get("source_id") or "youtube_transcripts")
    return item


def _annotate_index_message_roles(
    items: List[Dict[str, Any]], conn: Optional[Any], manifest: ScopeResolutionManifest,
    *, disclosure_tier: str,
) -> List[Dict[str, Any]]:
    """Retain attribution when an index view wins over the canonical message.

    An owner may resolve the provenance of already-selected index evidence even
    when the scope's canonical lane is narrower (work_context lists profiles).
    Below owner tier, read only message tables admitted by the scope. This adds
    coarse provenance, never names, and does not change selection or ranking.
    """
    if conn is None:
        return items
    tables = sorted(_MESSAGE_TABLES) if disclosure_tier == "owner_raw" else [
        t for t in (manifest.canonical_tables or []) if t in _MESSAGE_TABLES
    ]
    cache = {}
    for item in items:
        if item.get("retrieval_source") not in ("recent", "vector", "vector_context"):
            continue
        rid = str(item.get("record_id") or "")
        if not rid:
            continue
        if disclosure_tier == "owner_raw":  # The controller is the owner's to see only (review of topos#195).
            try:
                found = conn.execute("SELECT source_id, metadata_json FROM activity_events WHERE event_id=?", (rid,)).fetchone()
            except Exception:
                found = None
            if found is not None:
                from ..features.provenance.browser_actor import browser_actor, actor_label, is_browser_record, personal_browser_activity
                actor_row = {"event_id": rid, "source_id": found[0], "metadata_json": found[1]}
                if is_browser_record(actor_row):
                    actor = browser_actor(actor_row)
                    item["actor_kind"] = actor["kind"]
                    item["personal_interest_eligible"] = personal_browser_activity(actor_row)
                    if not item["personal_interest_eligible"]:
                        item["owner_authored"] = False
                    item["speaker_label"] = actor_label(actor_row)
                    item["browser_actor"] = actor
                    continue
        for table in tables:
            columns = "sender_type" if table == "ai_chat_messages" else "is_from_self, sender_id"
            try:
                found = conn.execute(f"SELECT {columns} FROM {table} WHERE message_id = ?", (rid,)).fetchone()
            except Exception:  # An unavailable source leaves attribution unknown.
                continue
            if found is None:
                continue
            row = {"record_id": rid}
            row.update(dict(zip(columns.split(", "), found)))
            owner = _message_row_owner(table, row, conn, cache)
            if owner is not None:
                item["owner_authored"] = owner
            item["speaker_role"] = (
                "owner" if owner is True else
                "assistant" if table == "ai_chat_messages" and str(row.get("sender_type") or "").lower() == "assistant" else
                "non_owner" if owner is False else "unknown"
            )
            break
    return items


def _collapse_fanout_children(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Drop a fan-out child when its own parent is in the same result set.

    A child and its parent describe one moment. Once a place hit carries the
    parent's narrative, a result holding both shows that narrative twice and
    spends two slots saying one thing — measured before the narrative was
    attached, a child's parent was already present in 55 of 55 sessions that
    surfaced one, so this is the common case rather than the corner.

    Collapsing is preferred to excluding children from retrieval outright: a
    child that surfaces WITHOUT its parent is the only way some asks reach the
    moment at all (the child is what carries the place name into the index), and
    it now brings the parent's text with it.

    Keyed on ``source_record_id``, the link the fan-out has always written and
    nothing had read.
    """
    parent_ids = {
        str(item.get("record_id") or "")
        for item in items
        if str(item.get("record_id") or "")
    }
    kept: List[Dict[str, Any]] = []
    for item in items:
        parent = str(item.get("source_record_id") or "").strip()
        if parent and parent != str(item.get("record_id") or "") and parent in parent_ids:
            continue
        kept.append(item)
    return kept


def _load_canonical_summary_items(
    *,
    manifest: ScopeResolutionManifest,
    adapters: AdapterBundle,
    query_text: str,
    source_ids: List[str],
    disclosure_tier: str = "owner_raw",
    rare_query_tokens: Optional[List[str]] = None,
    rare_query_token_groups: Optional[List[Dict[str, int]]] = None,
    browse_fallback: bool = False,
    plan=None,
    conn: Optional[Any] = None,
    exposure_visible: bool = True,
    ledger: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    # First-person asks (P3.3): message rows get owner-authorship treatment —
    # belief/identity asks hard-filter to owner-authored rows (another person's
    # stance must not enter the answer at all); the broader first-person flag
    # re-ranks owner rows first and prefixes non-owner rows with their speaker
    # so nothing they say can read as the owner's words. General recall
    # queries retain their text and order, but still carry speaker provenance.
    first_person = bool(getattr(plan, "first_person_intent", False)) if plan else False
    belief_intent = bool(getattr(plan, "first_person_belief", False)) if plan else False
    role_cache: Dict[str, Optional[bool]] = {}
    display_cache: Dict[str, str] = {}
    highlight_cache: Dict[str, str] = {}

    items: List[Dict[str, Any]] = []
    for table in manifest.canonical_tables or []:
        if _canonical_table_absent(adapters, table):
            # `connected_never_delivered` of the three supply states, and the choice is
            # the point. `delivered_then_emptied` is excluded by the evidence itself:
            # the writer that creates this table has never run, so nothing was ever
            # delivered and then removed. `no_source_connected` is a claim about the
            # INSTALL SET, not about this store, and it is the more actionable of the
            # two remaining — it sends the owner to add a connector. Saying it to an
            # owner who has connected one and is simply pre-first-sync is the same
            # false-absence this taxonomy exists to end (`_scope_supply_state` refuses
            # the symmetric guess for the symmetric reason). What the absent table does
            # evidence, first-hand, is that this store has never received a delivery.
            if ledger is not None:
                ledger.empty(
                    _N.CAUSE_STORE_EMPTY,
                    stage=_N.STAGE_RETRIEVAL,
                    reason=SUPPLY_NEVER_DELIVERED,
                    # Which store, for the owner's own logs. `detail` is dropped by
                    # `as_public`, so the diagnostic does not ride the wire.
                    detail={"table": table},
                )
            continue
        rows = _route_canonical_rows(
            adapters,
            table,
            manifest=manifest,
            query_text=query_text,
            source_ids=source_ids,
            limit=50,
            disclosure_tier=disclosure_tier,
            rare_query_tokens=rare_query_tokens,
            rare_query_token_groups=rare_query_token_groups,
            browse_fallback=browse_fallback,
            time_range=getattr(plan, "time_range", None) if plan else None,
        )
        for row in rows:
            item = _canonical_row_to_item(
                table,
                row,
                manifest=manifest,
                query_text=query_text,
                conn=conn,
                first_person=first_person,
                belief_intent=belief_intent,
                exposure_visible=exposure_visible,
                role_cache=role_cache,
                display_cache=display_cache,
                highlight_cache=highlight_cache,
                disclosure_tier=disclosure_tier,
            )
            if item is not None:
                items.append(item)
    items = _collapse_fanout_children(items)
    items.sort(key=lambda item: float(item.get("relevance_score") or 0.0), reverse=True)
    if first_person:
        # Strong downweight, not a drop: owner-authored rows first, exempt
        # (non-message) rows keep relative order, other-authored rows last.
        items.sort(key=lambda item: _owner_rank(item.get("owner_authored")))
    return items[:_SUMMARY_ITEM_CAP]


def _load_overheard_caption_items(
    *,
    manifest: ScopeResolutionManifest,
    adapters: AdapterBundle,
    query_text: str,
    source_ids: List[str],
    disclosure_tier: str = "owner_raw",
    rare_query_tokens: Optional[List[str]] = None,
    rare_query_token_groups: Optional[List[Dict[str, int]]] = None,
    plan=None,
    conn: Optional[Any] = None,
    exposure_visible: bool = True,
    ledger: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """Query-gated caption reader. Only called when ``query_admits_overheard``."""
    from .overheard import OVERHEARD_SOURCE_ID, OVERHEARD_TABLE

    if _canonical_table_absent(adapters, OVERHEARD_TABLE):
        return []
    first_person = bool(getattr(plan, "first_person_intent", False)) if plan else False
    belief_intent = bool(getattr(plan, "first_person_belief", False)) if plan else False
    if belief_intent:
        return []
    role_cache: Dict[str, Optional[bool]] = {}
    display_cache: Dict[str, str] = {}
    highlight_cache: Dict[str, str] = {}
    sid_filter = [OVERHEARD_SOURCE_ID] if OVERHEARD_SOURCE_ID in (source_ids or []) else (
        [s for s in (source_ids or []) if s] or [OVERHEARD_SOURCE_ID]
    )
    rows = _route_canonical_rows(
        adapters,
        OVERHEARD_TABLE,
        manifest=manifest,
        query_text=query_text,
        source_ids=sid_filter,
        limit=50,
        disclosure_tier=disclosure_tier,
        rare_query_tokens=rare_query_tokens,
        rare_query_token_groups=rare_query_token_groups,
    )
    items: List[Dict[str, Any]] = []
    for row in rows:
        item = _canonical_row_to_item(
            OVERHEARD_TABLE,
            row,
            manifest=manifest,
            query_text=query_text,
            conn=conn,
            first_person=first_person,
            belief_intent=belief_intent,
            exposure_visible=exposure_visible,
            role_cache=role_cache,
            display_cache=display_cache,
            highlight_cache=highlight_cache,
            retrieval_source="overheard:transcript_segments",
            disclosure_tier=disclosure_tier,
        )
        if item is None:
            continue
        item["actor_role"] = "ambient"
        item.setdefault("source_id", OVERHEARD_SOURCE_ID)
        items.append(item)
    items.sort(key=lambda i: float(i.get("relevance_score") or 0.0), reverse=True)
    if items and ledger is not None:
        try:
            ledger.record(
                _N.STAGE_RETRIEVAL,
                "contributed",
                "overheard_captions",
                detail={"contributed": len(items)},
            )
        except Exception:  # noqa: BLE001
            pass
    return items[:_SUMMARY_ITEM_CAP]


# --- entity-keyed retrieval (the entity-thread lane) ----------------------------------
#
# Everything above routes by SCOPE and filters by TIME. A question about a PERSON or a
# RECORD ("what happened with the Anthropic thread") is answered by whether the query's
# own words happen to appear in a row — keyword luck — while the entity graph that knows
# exactly which rows belong to that subject sits one join away and unreachable from the
# query path. This lane closes that: an entity already resolved from the request
# contributes ITS records as one more candidate source beside the scope routes.
#
# It is a contributor, not an access mode. Every plane still applies, and the code below
# is arranged so that it cannot be otherwise:
#
#   * disclosure tier — rows are only ever obtained from `_list_canonical_rows`, i.e.
#     `adapters.canonical.list(..., disclosure_tier=...)`, the same disclosed path the
#     canonical lane uses. `CanonicalStore.get()` would fetch a row BY ID with no tier
#     applied at all; this lane deliberately never calls it. The mention table supplies
#     an id SET which selects from disclosed rows — it never fetches around them.
#   * scope ceiling — only `manifest.canonical_tables` are scanned, so the lane can
#     reach nothing the scope does not already authorize.
#   * row-level guards — items come from `_canonical_row_to_item`, the one shared copy.
#   * black hole / exclusions / rare gate / time window — items join the same packet at
#     the same point as every other lane and are subject to all of them; the fields the
#     exclusion filter matches on (`canonical_table`, `entity_id`, `record_id`) are set
#     explicitly so a "but not X" cannot be walked around by arriving through this lane.

#: Rows pulled per canonical table per prefilter page. The prefilter is a superset of the
#: mention join (see `_load_entity_thread_items`); this bounds work, not membership.
_ENTITY_THREAD_SCAN_LIMIT = 200
#: Distinct surfaces that build that prefilter. `Dialogues` carries 722 mention rows on
#: this node and the surfaces repeat, so the first handful is the whole vocabulary.
_ENTITY_THREAD_SURFACE_CAP = 12
#: Mention rows read per request across all resolved entities, newest first.
_ENTITY_THREAD_MENTION_LIMIT = 600
#: Items the lane may contribute. A thread is evidence beside the scope routes, never a
#: replacement for them: an entity with hundreds of linked rows must not own the packet.
_ENTITY_THREAD_CAP = 8
#: Rows the PARTICIPATION join may contribute, owner view only: the newest messages of
#: the threads a contact-bound person takes part in. The mention join above reaches a
#: record because its text names the subject; a message someone SENDS does not name
#: them, so "what have I talked about with <person> lately" reached 1 of that contact's
#: 199 rows from the last 30 days on the live store (2026-10-21) while cadence facts
#: filled the packet. Sixteen is a readable slice of a thread, not the thread.
_ENTITY_PARTICIPATION_CAP = 16
#: Newest candidate rows read across the contact's threads before the time window and
#: the disclosed page decide; bounds work, not membership.
_ENTITY_PARTICIPATION_SCAN = 400
#: Packet slots reserved for participation rows when the lane has them (a fusion floor,
#: `min_per_source`): the thread is evidence, and ten of twenty-five leaves the facts,
#: edges and dossier lines their share.
_ENTITY_PARTICIPATION_SPINE = 10


def _entity_thread_entities(
    conn: Optional[Any],
    linked: List[Dict[str, Any]],
    *,
    manifest: ScopeResolutionManifest,
) -> Tuple[List[str], Dict[str, int]]:
    """Which resolved entities may contribute a thread — and a tally of who may not.

    Two entities are refused, both because of artefacts this node has actually produced:

    ``is_self`` — the owner's own entity links on ordinary first-person phrasing, and its
    "thread" is not a subject, it is the corpus. Contributing it would turn every question
    that happens to name the owner into an undirected dump. On this node the self row
    carries zero mentions, so the guard costs nothing today; it is here for the day the
    resolver starts attaching them.

    An entity outside an ACTIVE selector allow-list. The pipeline already suppresses a
    grantee query that names an unauthorized *person* before retrieval runs, but that
    check is person-shaped and this lane is not: under an active policy, an org or place
    thread would otherwise pull rows the requester's own words never matched. When a
    selector policy is in force this lane contributes only for explicitly accessible
    entities, and nothing at all if the read of `is_self` fails — an unverifiable
    resolution is not a resolution.
    """
    skipped: Dict[str, int] = {}
    ids = [str(e.get("entity_id") or "").strip() for e in linked or []]
    ids = [i for i in ids if i]
    if not ids or conn is None:
        return [], skipped

    placeholders = ",".join("?" for _ in ids)
    try:
        rows = conn.execute(
            f"SELECT entity_id, COALESCE(is_self, 0) FROM entities "
            f"WHERE entity_id IN ({placeholders})",
            ids,
        ).fetchall()
    except Exception as exc:  # noqa: BLE001 — fail closed: no lane rather than a blind one
        _note_lane_fault("entity_thread", exc)
        logger.debug("entity thread self-check unavailable: %s", exc)
        skipped["self_check_unavailable"] = len(ids)
        return [], skipped
    self_flags = {str(r[0]): bool(r[1]) for r in rows}

    kept: List[str] = []
    for entity_id in ids:
        if entity_id not in self_flags:
            skipped["unresolved"] = skipped.get("unresolved", 0) + 1
            continue
        if self_flags[entity_id]:
            skipped["is_self"] = skipped.get("is_self", 0) + 1
            continue
        kept.append(entity_id)
    return kept, skipped


def _participation_record_ids(
    conn: Optional[Any],
    linked: List[Dict[str, Any]],
    entity_ids: List[str],
    *,
    query_text: str,
    time_range: Optional[Tuple[str, str]],
) -> List[str]:
    """Newest message ids of the threads a contact-bound person takes part in.

    A list, newest first — a loader the fault inventory can replace with ``[]``
    (`test_lane_fault_injection.py`), and an empty one is the lane's own "nothing" exactly.
    Membership is by
    IDENTITY, not by text: the entity's contact, that contact's identifiers, every
    conversation one of those identifiers has sent to, and the newest rows of those
    conversations — the owner's replies included, since a conversation with someone is
    both sides of it. Nothing here reads a row body; the ids go to the disclosed list.

    Only the best-matching contact-bound entities take part, and "best" is the name
    that covers MOST of the ask, not the linker's score alone: the linker scores a
    single-word name found whole in the query as a full match, so on the owner's store
    a different person known by the first name alone linked at the same score as the
    contact the full name named, and would have brought their thread too. A bare first
    name that links several people at one span is honestly ambiguous and pulls each of
    their threads. The owner's own entity never qualifies (``is_self``), nor does an
    entity the resolver bound to no contact — an org or a place has no thread to sit in.

    The window is soft, on `_prefer_time_window`'s rule: rows inside the plan's range
    when any exist, else the newest rows, and the caller labels them.
    """
    if conn is None or not entity_ids:
        return []
    score_by_id = {
        str(e.get("entity_id") or ""): float(e.get("match_score") or 0.0) for e in (linked or [])
    }
    placeholders = ",".join("?" for _ in entity_ids)
    try:
        from ..features.entities.linking import normalize_name

        rows = conn.execute(
            f"SELECT entity_id, contact_id, normalized_name, aliases_json FROM entities "
            f"WHERE entity_id IN ({placeholders}) AND contact_id IS NOT NULL "
            f"AND COALESCE(is_self, 0) = 0",
            entity_ids,
        ).fetchall()
    except Exception as exc:  # noqa: BLE001 — fail closed: no lane rather than a blind one
        _note_lane_fault("entity_participation", exc)
        return []
    query_tokens = {t for t in normalize_name(str(query_text or "")).split() if len(t) >= 3}
    # (entity, contact, linker score, span): span is the characters of the ask covered by
    # the entity's name tokens, taken over its best name. An alias list that does not parse
    # is one name fewer, never a fault.
    bound: List[Tuple[str, str, float, int]] = []
    for r in rows:
        if not r[1]:
            continue
        names = [str(r[2] or "")]
        try:
            names += [normalize_name(a) for a in json.loads(r[3] or "[]")]
        except (TypeError, ValueError):
            names = names[:1]
        span = max(
            (sum(len(t) for t in set(n.split()) if len(t) >= 3 and t in query_tokens) for n in names if n),
            default=0,
        )
        bound.append((str(r[0]), str(r[1]), score_by_id.get(str(r[0]), 0.0), span))
    if not bound:
        return []
    # Span first: a first name covers both the contact it names in full and a namesake
    # equally, and that is the ambiguity. The linker's score only breaks a tie when no
    # name was found whole (a misspelling linked by token overlap).
    best_span = max(span for _, _, _, span in bound)
    if best_span > 0:
        contact_ids = sorted({cid for _, cid, _, span in bound if span == best_span})
    else:
        best_score = max(score for _, _, score, _ in bound)
        contact_ids = sorted({cid for _, cid, score, _ in bound if score >= best_score})
    try:
        ph = ",".join("?" for _ in contact_ids)
        identifiers = [
            str(r[0]).strip()
            for r in conn.execute(
                f"SELECT DISTINCT identifier FROM contact_identifiers WHERE contact_id IN ({ph})",
                contact_ids,
            ).fetchall()
            if r[0] is not None and str(r[0]).strip() and str(r[0]).strip().lower() != "self"
        ]
        if not identifiers:
            return []
        ph = ",".join("?" for _ in identifiers)
        conversations = [
            str(r[0])
            for r in conn.execute(
                f"SELECT DISTINCT conversation_id FROM conversation_messages "
                f"WHERE sender_id IN ({ph}) AND conversation_id IS NOT NULL",
                identifiers,
            ).fetchall()
            if r[0]
        ]
        if not conversations:
            return []
        ph = ",".join("?" for _ in conversations)
        try:
            dated = conn.execute(
                f"SELECT message_id, COALESCE(event_at, created_at) FROM conversation_messages "
                f"WHERE conversation_id IN ({ph}) "
                f"ORDER BY COALESCE(event_at, created_at) DESC LIMIT ?",
                [*conversations, _ENTITY_PARTICIPATION_SCAN],
            ).fetchall()
        except Exception:  # noqa: BLE001 — a store without event_at
            dated = conn.execute(
                f"SELECT message_id, created_at FROM conversation_messages "
                f"WHERE conversation_id IN ({ph}) ORDER BY created_at DESC LIMIT ?",
                [*conversations, _ENTITY_PARTICIPATION_SCAN],
            ).fetchall()
    except Exception as exc:  # noqa: BLE001 — same rule: no lane, never a partial one
        _note_lane_fault("entity_participation", exc)
        return []
    candidates = [(str(r[0]), r[1]) for r in dated if r[0]]
    if time_range:
        start = _parse_instant(time_range[0])
        end = _parse_instant(time_range[1])
        if start is not None and end is not None:
            in_window = []
            for rid, raw_ts in candidates:
                ts = _parse_instant(str(raw_ts).replace(" ", "T", 1) if raw_ts else None)
                if ts is not None and start <= ts <= end:
                    in_window.append((rid, raw_ts))
            if in_window:
                candidates = in_window
    return [rid for rid, _ in candidates]


def _entity_thread_mentions(
    conn: Optional[Any],
    entity_ids: List[str],
    *,
    tables: List[str],
) -> Tuple[Dict[str, Set[str]], Set[str], List[str], Dict[str, str]]:
    """The mention join: which records belong to these entities, and where they live.

    Returns ``(by_table, untabled, surfaces, entity_by_record)``.

    ``canonical_table`` is NULL on a real share of this node's mention rows (619 of
    4313). Those records are not dropped — they are carried in ``untabled`` and offered
    to every scanned table, where the record-id match decides. A mention that cannot say
    which table it came from is still a mention.

    ``surfaces`` are the observed mention strings, used ONLY to build a SQL prefilter.
    They never decide membership; the record-id sets above do.
    """
    by_table: Dict[str, Set[str]] = {}
    untabled: Set[str] = set()
    surfaces: List[str] = []
    entity_by_record: Dict[str, str] = {}
    if conn is None or not entity_ids:
        return by_table, untabled, surfaces, entity_by_record

    allowed = {str(t) for t in (tables or [])}
    placeholders = ",".join("?" for _ in entity_ids)
    try:
        rows = conn.execute(
            f"""
            SELECT entity_id, record_id, canonical_table, surface_text
            FROM entity_mentions
            WHERE entity_id IN ({placeholders})
            ORDER BY COALESCE(event_at, created_at) DESC
            LIMIT ?
            """,
            [*entity_ids, _ENTITY_THREAD_MENTION_LIMIT],
        ).fetchall()
    except Exception as exc:  # noqa: BLE001 — no mention table → no thread lane
        logger.debug("entity thread mention join unavailable: %s", exc)
        return by_table, untabled, surfaces, entity_by_record

    seen_surface: Set[str] = set()
    for entity_id, record_id, canonical_table, surface_text in rows:
        rid = str(record_id or "").strip()
        if not rid:
            continue
        entity_by_record.setdefault(rid, str(entity_id))
        table = str(canonical_table or "").strip()
        if not table:
            untabled.add(rid)
        elif table in allowed:
            by_table.setdefault(table, set()).add(rid)
        surface = str(surface_text or "").strip().lower()
        if (
            surface
            and len(surface) >= 3
            and surface not in seen_surface
            and len(surfaces) < _ENTITY_THREAD_SURFACE_CAP
        ):
            seen_surface.add(surface)
            surfaces.append(surface)
    return by_table, untabled, surfaces, entity_by_record


def _blackhole_filter_thread_mentions(
    by_table: Dict[str, Set[str]],
    untabled: Set[str],
    *,
    conn: Optional[Any],
    owner_view: bool,
) -> Tuple[Dict[str, Set[str]], Set[str]]:
    """THE BLACK HOLE, AT SOURCE — wire A of two.

    Every other plane on this lane withholds CONTENT; this one withholds
    EXISTENCE, so it cannot be applied to the rows on the way out — the protected
    records must never be read at all. For a lane that reaches rows through
    ``entity_mentions``, the honest place to stop is the mention set itself, and
    that is precisely the question ``BlackholeGuard.blocked_record_ids()``
    answers, from the same join, so it is asked rather than re-derived.

    Filtering RECORDS rather than entities is deliberate and is the whole filter:
    a record linked to both a protected entity and a visible one arrives under
    the visible entity's id, so dropping protected entities from ``entity_ids``
    would sail straight past it. The record set covers that case and the plain
    one together.

    Deliberately NOT recorded in the ledger, unlike every other refusal on this
    lane. ``as_public()`` leaves the node, and a narrowing line reading "an entity
    was withheld" is itself the confirmation of existence D5 exists to deny — the
    same reason the guard returns empty rows rather than raising, and the same
    reason the exit policy's own receipt is suppressed for non-owners in
    ``_build_summary_items``.

    **Why this is not a redundant copy of the exit filter.** Wire B
    (``_blackhole_policy_for_summary``) catches the same rows on the way out, so
    severing this one leaves the packet clean and every leak assertion green.
    What it does not leave alone is the RECEIPT: with this wire cut, the lane
    loads the protected records, and then records
    ``stage=retrieval, action=contributed, reason=entity_thread_lane`` in the
    PUBLIC ledger before wire B empties the answer. A grantee handed nothing plus
    a line saying the entity's thread lane contributed has been told, in a
    closed-set slug whose meaning the protocol guarantees, that the entity exists
    and has records. That converts hiding-by-absence into hiding-by-denial. It is
    factored out here so a test can sever exactly this wire and watch the ledger
    property go red — which is the only way the two wires are distinguishable.
    """
    if owner_view or conn is None:
        return by_table, untabled
    blocked_records = _blackhole_blocked_record_ids(conn)
    if not blocked_records:
        return by_table, untabled
    filtered = {
        table: ids
        for table, ids in (
            (table, ids - blocked_records) for table, ids in by_table.items()
        )
        if ids
    }
    return filtered, untabled - blocked_records


def _load_participation_items(
    *,
    manifest: ScopeResolutionManifest,
    adapters: AdapterBundle,
    conn: Optional[Any],
    linked: List[Dict[str, Any]],
    entity_ids: List[str],
    query_text: str,
    source_ids: List[str],
    disclosure_tier: str,
    first_person: bool,
    belief_intent: bool,
    exposure_visible: bool,
    plan,
    ledger: Optional[Any],
    thread_sink: Optional[Dict[str, Any]],
    role_cache: Dict[str, Optional[bool]],
    display_cache: Dict[str, str],
    highlight_cache: Dict[str, str],
    sender_entity_cache: Dict[str, Tuple[Optional[str], bool]],
) -> List[Dict[str, Any]]:
    """The newest rows of the subject's own threads, read through the disclosed page.

    Same guards as the mention join: ids come from `_participation_record_ids`, rows
    come from `_list_canonical_rows` (tiered, protected rows already withheld), items
    come from `_canonical_row_to_item`. What differs is the ORDER and the LABEL. A
    thread slice is ranked by recency, not by lexical overlap with "talked … lately",
    which no message says; and every row is labelled with who said it, because a
    thread read as bare sentences cannot be summarised as a conversation. The owner
    is "me" — this lane runs only on the owner's view.
    """
    table = "conversation_messages"
    ids = _participation_record_ids(
        conn, linked, entity_ids,
        query_text=query_text,
        time_range=getattr(plan, "time_range", None) if plan else None,
    )
    if not ids:
        return []
    order = {rid: index for index, rid in enumerate(ids)}
    rows = _list_canonical_rows(
        adapters,
        table,
        source_ids=source_ids,
        limit=len(ids),
        disclosure_tier=disclosure_tier,
        record_ids=ids,
    )
    items: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for row in rows:
        rid = str(row.get("record_id") or row.get("message_id") or "").strip()
        if not rid or rid not in order or rid in seen:
            continue
        seen.add(rid)
        item = _canonical_row_to_item(
            table,
            row,
            manifest=manifest,
            query_text=query_text,
            conn=conn,
            first_person=first_person,
            belief_intent=belief_intent,
            exposure_visible=exposure_visible,
            role_cache=role_cache,
            display_cache=display_cache,
            highlight_cache=highlight_cache,
            retrieval_source=f"entity_thread:{table}",
            disclosure_tier=disclosure_tier,
        )
        if item is None:
            continue
        item["canonical_table"] = table
        item["thread_role"] = "participant"
        text = str(item.get("summary_text") or "")
        if not text.startswith("["):
            owner = _message_row_owner(table, row, conn, role_cache)
            label = "me" if owner is True else _sender_display(
                conn, str(row.get("sender_id") or ""), display_cache
            )
            if label:
                text = f"[{label}] {text}"
                item["summary_text"] = text
                item["topic"] = text[:120]
        # Newest first IS the relevance of a thread slice; the lexical score the
        # builder computed is against words no message in the thread needs to say.
        item["relevance_score"] = round(1.0 - order[rid] / (len(ids) + 1), 4)
        items.append(item)
        if thread_sink is not None:
            thread_sink.setdefault("candidates", {})[f"{table}|{rid}"] = {
                "record_id": rid,
                "canonical_table": table,
                "entity_id": None,
                "event_at": item.get("event_at"),
                "speaker": _thread_speaker(
                    conn,
                    table,
                    row,
                    role_cache=role_cache,
                    display_cache=display_cache,
                    entity_cache=sender_entity_cache,
                ),
                "decision": _decision_marker(item.get("summary_text") or ""),
            }
    items.sort(key=lambda it: order.get(str(it.get("record_id") or ""), len(order)))
    kept = items[:_ENTITY_PARTICIPATION_CAP]
    if ledger is not None:
        # The same closed-set slug as the mention join: a reason is a protocol word
        # shared with the control plane and the app, and this is the same lane
        # reached by a second key. `detail.join` says which.
        ledger.record(
            _N.STAGE_RETRIEVAL,
            "contributed",
            "entity_thread_lane",
            dropped=max(0, len(items) - len(kept)),
            detail={
                "join": "participation",
                "linked_records": len(ids),
                "matched": len(items),
                "contributed": len(kept),
            },
        )
    return kept


def _load_entity_thread_items(
    *,
    manifest: ScopeResolutionManifest,
    adapters: AdapterBundle,
    conn: Optional[Any],
    linked: List[Dict[str, Any]],
    query_text: str,
    source_ids: List[str],
    disclosure_tier: str,
    first_person: bool,
    belief_intent: bool,
    exposure_visible: bool,
    plan=None,
    ledger: Optional[Any] = None,
    thread_sink: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """The entity's own records, contributed beside the scope routes.

    Two disclosed pages are read per scanned table and unioned:

    1. a ``contains`` prefilter on the entity's observed surfaces — a SQL scan of the
       WHOLE table, which is what lets an old thread record be reached at all; and
    2. a plain recency page, because the prefilter is only a superset of the join while
       the surface actually lives in a filtered column. Where it does not, page 1 is
       silently a subset — page 2 is the floor that stops that being invisible.

    Both go through `_list_canonical_rows`, so both are already disclosed to
    `disclosure_tier`. The record-id intersection then decides membership. Rows the
    entity does not own are dropped here and never enter the packet.

    `thread_sink` is the Q7 tap. It is filled from INSIDE this loop, with the row and
    the item both in hand, so a thread entry cannot exist for a record this lane did
    not itself produce: same entity resolution, same mention join, same black hole at
    source, same `_list_canonical_rows` disclosure, same `_canonical_row_to_item`
    guards. It carries ids, timestamps and closed-set labels — never row text — and
    it is only ever a CANDIDATE set: `_attach_topic_thread` intersects it with the
    packet's own surviving summaries, so fusion caps, the exit black hole and the
    request exclusions all subtract from the thread without this function knowing
    they exist.
    """
    tables = [str(t) for t in (manifest.canonical_tables or [])]
    if thread_sink is not None:
        thread_sink["message_tables"] = [t for t in tables if t in _MESSAGE_TABLES]
        thread_sink["non_message_tables"] = [t for t in tables if t not in _MESSAGE_TABLES]
    if not tables or not linked or conn is None:
        return []

    entity_ids, skipped = _entity_thread_entities(conn, linked, manifest=manifest)
    owner_view = str(disclosure_tier or "") == "owner_raw"
    if ledger is not None:
        for reason, count in sorted(skipped.items()):
            ledger.record(
                _N.STAGE_RETRIEVAL,
                "dropped_items",
                f"entity_thread_{reason}",
                dropped=count,
            )
    if not entity_ids:
        return []
    if thread_sink is not None:
        thread_sink["entities"] = list(entity_ids)

    role_cache: Dict[str, Optional[bool]] = {}
    display_cache: Dict[str, str] = {}
    highlight_cache: Dict[str, str] = {}
    sender_entity_cache: Dict[str, Tuple[Optional[str], bool]] = {}

    # The participation join — the subject's THREADS, beside the mention join's
    # records. Owner view only: a grantee's roster rule (`_thread_participants`)
    # already withholds who a conversation was with, and a lane that selects rows
    # by who sent them would hand that back one body at a time.
    participation: List[Dict[str, Any]] = []
    if owner_view and "conversation_messages" in tables:
        participation = _load_participation_items(
            manifest=manifest,
            adapters=adapters,
            conn=conn,
            linked=linked,
            entity_ids=entity_ids,
            query_text=query_text,
            source_ids=source_ids,
            disclosure_tier=disclosure_tier,
            first_person=first_person,
            belief_intent=belief_intent,
            exposure_visible=exposure_visible,
            plan=plan,
            ledger=ledger,
            thread_sink=thread_sink,
            role_cache=role_cache,
            display_cache=display_cache,
            highlight_cache=highlight_cache,
            sender_entity_cache=sender_entity_cache,
        )

    by_table, untabled, surfaces, entity_by_record = _entity_thread_mentions(
        conn, entity_ids, tables=tables
    )
    if not by_table and not untabled:
        return participation

    by_table, untabled = _blackhole_filter_thread_mentions(
        by_table, untabled, conn=conn, owner_view=owner_view
    )
    if not by_table and not untabled:
        return participation

    items: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    wanted_total = 0
    for table in tables:
        wanted = set(by_table.get(table) or set()) | untabled
        if not wanted:
            continue
        wanted_total += len(by_table.get(table) or set())
        rows: List[Dict[str, Any]] = []
        if surfaces:
            rows += _list_canonical_rows(
                adapters,
                table,
                source_ids=source_ids,
                limit=_ENTITY_THREAD_SCAN_LIMIT,
                disclosure_tier=disclosure_tier,
                contains=surfaces,
            )
        rows += _list_canonical_rows(
            adapters,
            table,
            source_ids=source_ids,
            limit=_ENTITY_THREAD_SCAN_LIMIT,
            disclosure_tier=disclosure_tier,
        )
        for row in rows:
            rid = str(row.get("record_id") or row.get("message_id") or "").strip()
            if not rid or rid not in wanted:
                continue
            key = f"{table}|{rid}"
            if key in seen:
                continue
            seen.add(key)
            item = _canonical_row_to_item(
                table,
                row,
                manifest=manifest,
                query_text=query_text,
                conn=conn,
                first_person=first_person,
                belief_intent=belief_intent,
                exposure_visible=exposure_visible,
                role_cache=role_cache,
                display_cache=display_cache,
                highlight_cache=highlight_cache,
                retrieval_source=f"entity_thread:{table}",
                disclosure_tier=disclosure_tier,
            )
            if item is None:
                continue
            # The keys the exclusion filter matches on. An "everything about the
            # install rewrite but not Anthropic" ask has to be able to reach a row
            # that arrived because of an entity, by the same entity.
            item["canonical_table"] = table
            entity_id = entity_by_record.get(rid)
            if entity_id:
                item["entity_id"] = entity_id
            items.append(item)
            if thread_sink is not None and table in _MESSAGE_TABLES:
                # The Q7 tap. Speaker and decision marker are read HERE, off the
                # disclosed row, because neither survives into the item: the item
                # only carries `speaker_label` on a first-person plan, and a thread
                # must be able to say who spoke on any phrasing of the question.
                thread_sink.setdefault("candidates", {})[key] = {
                    "record_id": rid,
                    "canonical_table": table,
                    "entity_id": entity_id,
                    "event_at": item.get("event_at"),
                    "speaker": _thread_speaker(
                        conn,
                        table,
                        row,
                        role_cache=role_cache,
                        display_cache=display_cache,
                        entity_cache=sender_entity_cache,
                    ),
                    "decision": _decision_marker(item.get("summary_text") or ""),
                }

    items = _prefer_time_window(items, getattr(plan, "time_range", None) if plan else None)
    items.sort(key=lambda item: float(item.get("relevance_score") or 0.0), reverse=True)
    kept = items[:_ENTITY_THREAD_CAP]
    if participation:
        # The thread first, then the rows that merely mention the name: the fusion
        # floor promotes this lane's head, and on "what did we talk about" the head
        # is the conversation, not a message elsewhere that named the person.
        in_thread = {f"{it.get('canonical_table')}|{it.get('record_id')}" for it in participation}
        kept = participation + [
            it for it in kept
            if f"{it.get('canonical_table')}|{it.get('record_id')}" not in in_thread
        ]
    if ledger is not None:
        # The lane's own coverage line: how many of the thread's records the scan
        # actually reached. `matched` short of `linked` is the honest shape of a
        # truncated scan — the alternative is a thread that quietly answers with part
        # of itself and says nothing about the rest.
        ledger.record(
            _N.STAGE_RETRIEVAL,
            "contributed",
            "entity_thread_lane",
            dropped=max(0, len(items) - len(kept)),
            detail={
                "entities": len(entity_ids),
                "linked_records": wanted_total,
                "matched": len(items),
                "contributed": len(kept),
                "tables": sorted(by_table),
            },
        )
    return kept


# --- Q3: the entity-anchored window ---------------------------------------------------
#
# The lane above answers "which rows belong to this subject". This one answers a
# question no lane could: *when*. "What did I miss while I was heads-down on the
# classifier?" names no dates, and every window this pipeline can build is parsed out
# of the words — an explicit range, a relative phrase, a differenced pair. The period
# the owner means is in their own activity, so it is read from the subject's mention
# density (`entity_window.py` holds the method and the refusals; nothing there touches
# a database).
#
# THE SURFACE THE DENSITY MAY SEE. A date is content: "you were busy with X between
# the 4th and the 11th" is a claim about the owner's life, derived from records. So
# the mentions that vote are bounded to the record surface THIS GRANT authorizes,
# proved two ways and never assumed:
#
#   * `manifest.canonical_tables` — a mention naming a table the grant does not name
#     does not vote. A mention with a NULL `canonical_table` cannot prove which table
#     it came from, so it does not vote either; the thread lane can carry those rows
#     because a disclosed row later confirms them, and there is no such confirmation
#     here.
#   * `triage_verdicts.record_id`, and only for a scope whose own content IS the
#     triage analytics (`attention_summary` in `signal_objects`). `attention:read`
#     names zero canonical tables — its content is digests computed over exactly this
#     record surface — so under the table bound alone the mode would be structurally
#     unreachable on the one scope that owns the triage it exists to window. The
#     record ids are the ones the grant's own answers already summarize; the join
#     reads their mention DATES and nothing else.
#
# A scope that authorizes neither surface derives nothing (`entity_window_no_mentions`),
# which is the fail-closed direction.
#
# Then the same planes as any other row, before the arithmetic rather than after it:
# the entity admission gate (`_entity_thread_entities`: is_self, selector allow-list,
# fail-closed on an unreadable self flag), the source bound, the black hole at source,
# and the Q5 request exclusions. Order matters — a window shaped by records the caller
# may not see is a leak whatever the packet ends up holding, because the DATES leave
# the node in `packet["time_window"]`.

#: Mention rows read for the density, newest first. Past this node's largest entity
#: (`Dialogues`, 722 rows), so the cap bounds work and not membership. Where it does
#: bite it truncates the OLD end of the span, which raises the mean daily rate and
#: therefore the hot-day threshold: truncation makes the method more reluctant to
#: name a period, never more confident about one.
_ENTITY_WINDOW_MENTION_LIMIT = 2000


def _entity_window_day_counts(
    conn: Optional[Any],
    entity_ids: List[str],
    *,
    tables: List[str],
    source_ids: List[str],
    analytics_surface: bool,
    blocked_records: Set[str],
    excluded_records: Set[str],
) -> Dict[str, int]:
    """Mentions per calendar day, over the record surface the grant authorizes.

    The two membership proofs are OR'd in SQL rather than unioned in Python so the
    ``LIMIT`` applies to ADMITTED rows: a limit applied before the bound would let an
    unreachable table crowd out the reachable ones and silently thin the density.

    Nothing is returned about what the guards removed. The black-hole drop count is
    withheld for the same reason ``_blackhole_filter_thread_mentions`` records no
    ledger line: "n mentions were withheld" is a confirmation of existence, and a
    count is as good a confirmation as a name.
    """
    if conn is None or not entity_ids:
        return {}
    allowed_tables = [str(t) for t in (tables or []) if str(t or "").strip()]
    if not allowed_tables and not analytics_surface:
        return {}

    params: List[Any] = list(entity_ids)
    entity_ph = ",".join("?" for _ in entity_ids)
    surface_clauses: List[str] = []
    if allowed_tables:
        table_ph = ",".join("?" for _ in allowed_tables)
        surface_clauses.append(f"canonical_table IN ({table_ph})")
        params.extend(allowed_tables)
    if analytics_surface:
        surface_clauses.append("record_id IN (SELECT record_id FROM triage_verdicts)")
    where = [f"entity_id IN ({entity_ph})", "(" + " OR ".join(surface_clauses) + ")"]
    if source_ids:
        # An empty `source_ids` is "the grant named no source", not "any source".
        # A non-empty one is a bound, and a mention that cannot say which source it
        # came from cannot prove it is inside that bound.
        source_ph = ",".join("?" for _ in source_ids)
        where.append(f"source_id IN ({source_ph})")
        params.extend(str(s) for s in source_ids)
    params.append(_ENTITY_WINDOW_MENTION_LIMIT)

    try:
        rows = conn.execute(
            f"""
            SELECT record_id, COALESCE(event_at, created_at)
            FROM entity_mentions
            WHERE {" AND ".join(where)}
            ORDER BY COALESCE(event_at, created_at) DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    except Exception as exc:  # noqa: BLE001 — no mention table → no derived window
        logger.debug("entity window density unavailable: %s", exc)
        return {}

    counts: Dict[str, int] = {}
    for record_id, stamp in rows:
        rid = str(record_id or "").strip()
        if not rid or rid in blocked_records or rid in excluded_records:
            continue
        day = str(stamp or "")[:10]
        if len(day) != 10:
            continue
        counts[day] = counts.get(day, 0) + 1
    return counts


def _derive_entity_anchored_window(
    *,
    manifest: ScopeResolutionManifest,
    conn: Optional[Any],
    query_text: str,
    source_ids: List[str],
    disclosure_tier: str,
    ledger: Optional[Any] = None,
) -> Optional[DerivedWindow]:
    """Resolve "while I was heads-down on X" to a date range, or refuse to.

    ``None`` means *no derivation was attempted* and the turn proceeds exactly as it
    does today. A :class:`DerivedWindow` carrying a ``refusal`` means the attempt was
    made and the data would not support a period — which is an answer, and is carried
    to the caller as one.

    The subject is resolved by ``link_query_entities`` — the one resolver, not a second
    one — against the connection the density will be READ from, which is deliberately
    not the planner's. ``build_query_plan`` runs on the global db because the clock and
    the eval's pinned `now` live there, so on a bundle pointed at another database
    ``plan.entities`` holds ids from a corpus this window would then count mentions in.
    That is the cross-db class ``_bundle_is_global_db`` exists to name, and it is why
    ``_build_summary_items`` re-links the same way for the lanes.
    """
    linked: List[Dict[str, Any]] = []
    if conn is not None and query_text:
        try:
            from ..features.entities.linking import link_query_entities

            linked = list(link_query_entities(conn, query_text) or [])
        except Exception as exc:  # noqa: BLE001 — no resolver → no window
            logger.debug("entity window linking unavailable: %s", exc)
    if str(disclosure_tier or "") != "owner_raw" and conn is not None:
        from ..features.lifecycle.blackhole_guard import BlackholeGuard, CallerClass

        linked = BlackholeGuard(conn, caller_class=CallerClass.GRANTEE, view=_off_limits_view()
                                ).filter_observed_canonical_rows(linked, canonical_table="entities")
    entity_ids, _skipped = _entity_thread_entities(conn, linked, manifest=manifest)
    if not entity_ids:
        # The admission gate refused every candidate (unresolved, is_self, or outside
        # an active selector allow-list). No detail: which of the three it was is the
        # gate's business, and on the grantee path it is the answer to a question the
        # grantee is not allowed to ask.
        if ledger is not None:
            ledger.record(_N.STAGE_PLANNER, "not_applied", REFUSAL_UNRESOLVED)
        return DerivedWindow(refusal=REFUSAL_UNRESOLVED)

    excluded_records: Set[str] = set()
    if query_text:
        from .exclusion import KIND_ENTITY, _record_ids_mentioning, parse_exclusions

        spec = parse_exclusions(query_text, conn)
        if spec.requested:
            if not spec.fully_enforced or any(t.kind != KIND_ENTITY for t in spec.targets):
                # A category or tier exclusion ("nothing from work", "no private
                # rows") subtracts records this join cannot identify, and an
                # unresolved fragment subtracts records nobody can. Either way the
                # density would be computed over a corpus the owner asked to shrink,
                # and a window derived from it would be shaped by the very rows they
                # excluded. Derive nothing rather than derive it wrong.
                if ledger is not None:
                    ledger.record(_N.STAGE_PLANNER, "not_applied", "exclusion_enforced")
                return None
            for target in spec.targets:
                excluded_records |= _record_ids_mentioning(conn, target.entity_ids)

    owner_view = str(disclosure_tier or "") == "owner_raw"
    blocked_records: Set[str] = set()
    if not owner_view:
        blocked_records = _blackhole_blocked_record_ids(conn)

    day_counts = _entity_window_day_counts(
        conn,
        entity_ids,
        tables=[str(t) for t in (manifest.canonical_tables or [])],
        source_ids=[str(s) for s in (source_ids or [])],
        analytics_surface="attention_summary" in (manifest.signal_objects or []),
        blocked_records=blocked_records,
        excluded_records=excluded_records,
    )
    window = derive_window_from_days(day_counts, entity_ids=entity_ids)

    if ledger is not None:
        # The public line is three slugs; the arithmetic and the dates ride `detail`,
        # which never leaves the node. A derived range IS content — it says when the
        # owner was busy — and the caller reads it off `packet["time_window"]`, where
        # a parsed window has always been published and where it can be disputed.
        detail: Dict[str, Any] = dict(window.as_ledger_public())
        if window.resolved:
            detail["time_range"] = [window.start, window.end]
        ledger.record(
            _N.STAGE_PLANNER,
            "windowed" if window.resolved else "not_applied",
            REASON_DERIVED if window.resolved else (window.refusal or REFUSAL_UNRESOLVED),
            detail=detail,
        )
    return window


def _attention_items_in_window(
    items: List[Dict[str, Any]],
    window: Optional[DerivedWindow],
) -> Tuple[List[Dict[str, Any]], int]:
    """Keep the triage digests that fall inside a derived window.

    The triage itself is NOT reimplemented — `triage_verdicts` already holds the
    analytics and `_load_attention_summary_items` already shapes the digests computed
    from them. All that happens here is that a window selects among days that were
    going to be served anyway, which is the whole of "run the existing triage inside
    the derived window".

    A digest's day is read off its `record_id`, which is the `signal_objects` key and
    ends in the date the loader already sorts on. An item whose key carries no
    readable date is KEPT: a window that silently deleted evidence on a formatting
    accident would be indistinguishable from a quiet week.
    """
    if window is None or not window.resolved or not items:
        return items, 0
    kept: List[Dict[str, Any]] = []
    for item in items:
        tail = str(item.get("record_id") or "").rsplit(":", 1)[-1]
        dated = len(tail) == 10 and tail[4] == "-" and tail[7] == "-"
        if dated and not (window.start <= tail <= window.end):
            continue
        kept.append(item)
    return kept, len(items) - len(kept)


# --- Q7: the topic thread ------------------------------------------------------------
#
# The entity-thread lane above answers "which rows belong to this subject". It does not
# answer the question the owner actually asks about a subject: *who did I talk to about
# the classifier, and what did we decide?* Three things are missing from a ranked list
# and none of them can be recovered downstream:
#
#   * ORDER. A thread is a sequence. Ranked by relevance, the reply that settled the
#     argument can sit above the question that started it, and no consumer can put them
#     back — `event_at` is on the items, but "these items are one conversation, in this
#     order" is a claim only retrieval is in a position to make.
#   * PARTICIPANTS. "Who" is a first-class answer, not something to infer by reading
#     speaker labels off prose — which are only attached at all on a first-person plan.
#   * DECISIONS. Where the thread resolved, if it did. "A thread, no identifiable
#     decision" is a real answer and has to be sayable.
#
# THE THREAD IS A PROJECTION, NEVER A SOURCE. Every entry names a record that is already
# in `packet["summaries"]`: candidates are tapped from inside the entity-thread lane's
# own loop and then intersected with the packet at the very end of `retrieve()`, after
# the fusion cap, after the exit black hole, after the request exclusions. There is no
# code path by which the thread can carry a row the answer does not already carry, which
# is why it needs no plane of its own — it inherits all of them, and severing any one of
# them empties the thread with it.
#
# The one disclosure the thread makes that the items do not is the PARTICIPANT ROSTER: a
# person's name derived from `contacts`. That gets its own rule (`_thread_participants`)
# — named for the owner, counted for everyone else.

#: Thread entries returned. A thread is an outline of the conversation, not a transcript;
#: the rows themselves are already in `summaries` and are not duplicated here.
_TOPIC_THREAD_ITEM_CAP = 24
#: Distinct participants named. Past this the honest shape is a count.
_TOPIC_THREAD_PARTICIPANT_CAP = 12
#: Decision points reported. A "thread" with twenty decisions is a lexical false positive
#: farm, not a decision list.
_TOPIC_THREAD_DECISION_CAP = 6

#: Conservative, closed, and lexical ON PURPOSE. A decision point is a strong claim about
#: the owner's own history, and the failure that matters is a false one — telling someone
#: they decided something they did not. Every phrase here is an explicit performative of
#: settling; nothing inferential ("maybe we should", "I think we'll") is in the list, and
#: the marker emitted is a slug from a fixed set, never the matched words.
_DECISION_MARKERS: Tuple[Tuple[str, str], ...] = (
    ("we decided", "decided"),
    ("we've decided", "decided"),
    ("we have decided", "decided"),
    ("i decided", "decided"),
    ("i've decided", "decided"),
    ("decided to", "decided"),
    ("the decision is", "decided"),
    ("we agreed", "agreed"),
    ("agreed to", "agreed"),
    ("agreed on", "agreed"),
    ("we settled on", "settled_on"),
    ("settled on", "settled_on"),
    ("let's go with", "chose"),
    ("lets go with", "chose"),
    ("we'll go with", "chose"),
    ("going with", "chose"),
    ("we chose", "chose"),
    ("we picked", "chose"),
    ("signed off", "signed_off"),
    ("locked in", "locked_in"),
    ("final call", "final"),
)
#: The slugs `_decision_marker` may return. Closed set: a decision point that leaves the
#: node carries one of these and nothing else.
DECISION_MARKERS = frozenset(marker for _, marker in _DECISION_MARKERS)

#: The word immediately before a performative can un-say it, and a substring match
#: cannot see that. "have we decided anything yet?" contains "we decided" and is the
#: OPPOSITE of a decision — it is the question that gets asked when nothing was settled.
#: Interrogative auxiliaries, conditionals and negations are the whole of the closed
#: list; apostrophes are stripped before the comparison so "haven't" lands on "havent".
_DECISION_DISQUALIFIERS = frozenset(
    {
        "before",
        "did",
        "didnt",
        "do",
        "dont",
        "had",
        "hadnt",
        "has",
        "hasnt",
        "have",
        "havent",
        "how",
        "if",
        "never",
        "not",
        "unless",
        "until",
        "what",
        "when",
        "whether",
        "why",
    }
)


def _decision_marker(text: str) -> Optional[str]:
    """Which closed-set decision marker this row's text carries, if any.

    Every occurrence is checked, not just the first: one hedged mention of a phrase
    must not suppress a real settling later in the same row.
    """
    blob = " ".join(str(text or "").lower().split())
    if not blob:
        return None
    for phrase, marker in _DECISION_MARKERS:
        start = 0
        while True:
            idx = blob.find(phrase, start)
            if idx < 0:
                break
            preceding = blob[:idx].replace("'", "").replace("\u2019", "").split()
            if not preceding or preceding[-1] not in _DECISION_DISQUALIFIERS:
                return marker
            start = idx + 1
    return None


def _sender_entity(
    conn: Optional[Any],
    sender_id: str,
    cache: Dict[str, Tuple[Optional[str], bool]],
) -> Tuple[Optional[str], bool]:
    """``sender_id`` → ``(entity_id, is_self)`` through the contact the identifier names.

    This is NOT a second resolver. The topic is resolved by `link_query_entities` and
    nothing here touches that. This is the entity plane's own `is_self` and alias
    handling applied to a SPEAKER: the graph already links a contact row to an entity
    (`entities.contact_id`), and the same join tells us whether the speaker is the
    owner — which is the difference between "you and Sam" and "you, you and Sam".
    """
    key = str(sender_id or "").strip()
    if not key:
        return None, False
    if key in cache:
        return cache[key]
    result: Tuple[Optional[str], bool] = (None, False)
    if conn is not None:
        try:
            row = conn.execute(
                """
                SELECT e.entity_id, COALESCE(e.is_self, 0)
                FROM contact_identifiers ci
                JOIN entities e ON e.contact_id = ci.contact_id
                WHERE ci.identifier = ?
                LIMIT 1
                """,
                (key,),
            ).fetchone()
            if row:
                result = (str(row[0]), bool(row[1]))
        except Exception as exc:  # noqa: BLE001 — no contact graph → an unnamed speaker
            logger.debug("thread speaker entity lookup unavailable: %s", exc)
    cache[key] = result
    return result


def _thread_speaker(
    conn: Optional[Any],
    table: str,
    row: Dict[str, Any],
    *,
    role_cache: Dict[str, Optional[bool]],
    display_cache: Dict[str, str],
    entity_cache: Dict[str, Tuple[Optional[str], bool]],
) -> Dict[str, Any]:
    """Who spoke this row: ``owner``, ``assistant``, a ``person``, or ``unknown``.

    Ownership is decided by `_message_row_owner` — the same reader the canonical lane
    uses — and then corroborated by the speaker's own entity: a `sender_id` that
    resolves to an `is_self` entity is the owner however the row's flags are shaped.
    The owner is never a named participant of their own thread.

    A model turn is typed `assistant` and is deliberately not a person. Counting one as
    a participant would answer "who did I talk to about the classifier" with a chatbot.
    """
    owner = _message_row_owner(table, row, conn, role_cache)
    if table == "ai_chat_messages":
        if owner is True:
            return {"kind": "owner"}
        label = str(row.get("sender_type") or "assistant").strip() or "assistant"
        return {"kind": "assistant", "label": label}
    sender_id = str(row.get("sender_id") or "").strip()
    entity_id, is_self = _sender_entity(conn, sender_id, entity_cache)
    if owner is True or is_self or sender_id.lower() == "self":
        if owner is True or _written_by_owner_door(conn, table, row):
            return {"kind": "owner"}
        # A grantee's or an app's row that names the owner as its speaker.
        return {"kind": "unknown"}
    if not sender_id:
        return {"kind": "unknown"}
    # `label` IS A NAME OR IT IS EMPTY. `_sender_display` ends in
    # `name or sender_id`, which is right for owner prose (a quoted message still
    # needs an attribution when the contact is unnamed) and WRONG for a roster
    # entry, where the fallback puts a raw phone number or email address under the
    # one key the disclosure plane treats as a display name. The identifier is
    # carried separately so `_thread_participants` decides, per tier, whether the
    # reader is entitled to it.
    display = _sender_display(conn, sender_id, display_cache)
    return {
        "kind": "person",
        "label": display if display and display != sender_id else "",
        "entity_id": entity_id,
        "sender_id": sender_id,
    }


def _thread_participants(
    speakers: List[Dict[str, Any]],
    *,
    conn: Optional[Any],
    disclosure_tier: str,
    manifest: ScopeResolutionManifest,
) -> Tuple[List[Dict[str, Any]], bool, int]:
    """The participant set — ``(roster, owner_participated, withheld)``.

    Three planes decide what a roster entry may say, in this order:

    1. **The black hole.** A protected person is removed with no trace: not named, not
       counted, not ledgered. A roster of two that says "and one withheld" has confirmed
       the existence of the third, which is the single thing D5 rules out. Applied by id
       AND by name, because a speaker reaches this function through `contacts` and may
       never have been bound to an entity id at all.
    2. **The disclosure tier.** Names are the owner's. At `owner_raw` the roster is
       named; below it, a person is counted and not named — the grantee learns that the
       thread had three counterparties, not who they were. This is strictly narrower
       than `speaker_label`, which the canonical lane already attaches to prose on a
       first-person plan.
    3. **The selector policy.** Where a grant names accessible entities, those entities
       may be named below `owner_raw` too — the grant is the naming. It licenses a
       NAME and nothing else: an entity the grant names but `contacts` does not is
       still not disclosed, because the only string available for it is a raw
       identifier and an identifier is not a name.

    Two fields the roster does NOT carry below `owner_raw`, whatever the tier says
    about naming: `entity_id`, which is a stable pseudonymous join key and therefore
    owner-only on exactly the rule Q1 applies to it (`_attach_commitment_report`), and
    `sender_id`, which is the raw phone number or email itself.

    `owner_participated` is a boolean and never an entry: the owner does not need to be
    told their own name, and a roster that carries it is one field away from being a
    self-identifier in a grantee payload.
    """
    owner_view = str(disclosure_tier or "") == "owner_raw"
    blocked_ids: Set[str] = set()
    blocked_terms: Any = None
    normalize = None
    # The routine lane's rule for what is carried and waiting (see the summary policy). Read apart from
    # the store read below and never skipped: if it cannot be built the roster is not built either.
    carried = _carried_items(conn)
    try:
        from ..features.lifecycle.blackhole import (
            blackholed_entity_ids,
            normalize_entity_name,
            off_limits_terms,
        )

        view = _off_limits_view()
        blocked_ids = set(blackholed_entity_ids(conn, view=view) or set())
        blocked_terms = off_limits_terms(conn, view=_name_scan_view(carried))
        normalize = normalize_entity_name
    except Exception as exc:  # noqa: BLE001 — no black-hole store → nothing protected
        logger.debug("thread participant blackhole read skipped: %s", exc)

    owner_participated = False
    withheld = 0
    seen: Set[str] = set()
    roster: List[Dict[str, Any]] = []
    for speaker in speakers:
        kind = str(speaker.get("kind") or "unknown")
        if kind == "owner":
            owner_participated = True
            continue
        if kind == "unknown":
            continue
        if kind == "assistant":
            key = "assistant"
            if key in seen:
                continue
            seen.add(key)
            roster.append({"kind": "assistant", "label": speaker.get("label") or "assistant"})
            continue

        entity_id = str(speaker.get("entity_id") or "") or None
        label = str(speaker.get("label") or "").strip()
        identifier = str(speaker.get("sender_id") or "").strip()
        if entity_id and entity_id in blocked_ids:
            continue
        if blocked_terms and normalize is not None:
            # Both surfaces, because `label` is now a NAME or nothing: a protected
            # person with no display name would otherwise reach the roster through
            # their bare identifier with nothing for the term match to read.
            if any(
                blob and blocked_terms.found_in(blob)
                for blob in (normalize(label), normalize(identifier))
            ):
                continue
        if carried is not None and carried.names([entity_id or "", label, identifier]):
            continue
        key = entity_id or f"sender:{identifier}"
        if key in seen:
            continue
        seen.add(key)
        nameable = owner_view
        # THE IDENTIFIER IS OWNER-ONLY, on the same rule as the name it stands in for.
        # An unnamed roster entry carrying `entity_id` is a stable pseudonymous JOIN
        # KEY: a lower-tier caller could count distinct counterparties, watch who
        # recurs across sessions, and de-anonymize a roster through another source.
        # Q1 gates the identical field the
        # same way (`_attach_commitment_report`: `if owner_view and c.get("entity_id")`);
        # this is that rule, not a second one. `sender_id` never enters the roster at
        # all — it is a raw identifier with no tier that makes it a name.
        display = label or (identifier if owner_view else "")
        entry: Dict[str, Any] = {"kind": "person"}
        if owner_view and entity_id:
            entry["entity_id"] = entity_id
        if nameable and display:
            entry["label"] = display
        else:
            withheld += 1
        roster.append(entry)

    if len(roster) > _TOPIC_THREAD_PARTICIPANT_CAP:
        roster = roster[:_TOPIC_THREAD_PARTICIPANT_CAP]
    return roster, owner_participated, withheld


def _attach_topic_thread(
    packet: Dict[str, Any],
    sink: Optional[Dict[str, Any]],
    *,
    conn: Optional[Any],
    disclosure_tier: str,
    manifest: ScopeResolutionManifest,
    ledger: Optional[Any] = None,
) -> None:
    """Assemble the thread over the rows the packet actually kept, and attach it.

    Called at the END of `retrieve()` — after the fusion cap, after
    `_blackhole_policy_for_summary`, after `_enforce_request_exclusions` — precisely so
    that every one of those subtractions has already happened to the set this reads. The
    intersection below is the whole privacy argument: a candidate that is not in
    `packet["summaries"]` is not in the thread, whatever removed it and whether or not
    this function knows the remover exists.
    """
    if not isinstance(sink, dict) or not sink:
        return
    summaries = packet.get("summaries")
    if not isinstance(summaries, list):
        return
    entities = [str(e) for e in (sink.get("entities") or [])]
    if not entities:
        # The topic never resolved to an entity. `_entity_thread_entities` has already
        # said why on the ledger (unresolved / is_self / selector); a second line here
        # would be the same refusal counted twice.
        return

    message_tables = [str(t) for t in (sink.get("message_tables") or [])]
    if not message_tables:
        if ledger is not None:
            ledger.record(
                _N.STAGE_RETRIEVAL,
                "not_applied",
                "topic_thread_not_message_scope",
                detail={"tables": [str(t) for t in (sink.get("non_message_tables") or [])]},
            )
        return

    surviving: Dict[str, Dict[str, Any]] = {}
    for item in summaries:
        rid = str(item.get("record_id") or "").strip()
        if rid and rid not in surviving:
            surviving[rid] = item

    candidates = dict(sink.get("candidates") or {})
    kept: List[Dict[str, Any]] = []
    for candidate in candidates.values():
        rid = str(candidate.get("record_id") or "")
        item = surviving.get(rid)
        if item is None:
            continue
        table = str(item.get("canonical_table") or "")
        if table and table != candidate.get("canonical_table"):
            continue
        kept.append({**candidate, "blackhole_protected": bool(item.get("blackhole_protected"))})

    if not kept:
        # ONLY reportable when there were candidates to lose. A line saying "the thread
        # emptied, dropped=0" is emitted on exactly the path where the wire-A black hole
        # removed the subject's mentions at source, and it tells a grantee — in a slug
        # whose meaning the protocol guarantees — that the entity they named resolved
        # and has a thread. That converts hiding-by-absence into hiding-by-denial, the
        # one thing D5 forbids. With no candidates the entity-thread lane has already
        # said whatever is sayable; a second line here can only add the leak.
        if ledger is not None and candidates:
            ledger.record(
                _N.STAGE_RETRIEVAL,
                "emptied",
                "topic_thread_no_message_rows",
                dropped=len(candidates),
                detail={"entities": len(entities), "tables": sorted(message_tables)},
            )
        return

    # ORDERING IS THE ANSWER. Ascending, oldest first, because a thread is read
    # forwards: the question, then the argument, then the decision. A row with no
    # timestamp cannot be placed in a sequence and is not given a false position — it is
    # excluded from the ordering and counted, so "three of the eleven rows carry no time"
    # is visible instead of silently sorting to one end.
    dated = [entry for entry in kept if str(entry.get("event_at") or "").strip()]
    undated = len(kept) - len(dated)
    dated.sort(key=lambda entry: str(entry.get("event_at")))
    ordered = dated[:_TOPIC_THREAD_ITEM_CAP]

    if not ordered:
        if ledger is not None:
            ledger.record(
                _N.STAGE_RETRIEVAL,
                "emptied",
                "topic_thread_no_message_rows",
                dropped=len(kept),
                detail={"undated": undated, "entities": len(entities)},
            )
        return

    roster, owner_participated, withheld = _thread_participants(
        [entry.get("speaker") or {} for entry in ordered],
        conn=conn,
        disclosure_tier=disclosure_tier,
        manifest=manifest,
    )

    thread_items: List[Dict[str, Any]] = []
    decisions: List[Dict[str, Any]] = []
    stores: Set[str] = set()
    for ordinal, entry in enumerate(ordered):
        table = str(entry.get("canonical_table") or "")
        stores.add(table)
        speaker = entry.get("speaker") or {}
        node: Dict[str, Any] = {
            "ordinal": ordinal,
            "record_id": entry.get("record_id"),
            "canonical_table": table,
            "event_at": entry.get("event_at"),
            "speaker_kind": str(speaker.get("kind") or "unknown"),
        }
        if entry.get("entity_id"):
            node["entity_id"] = entry["entity_id"]
        if entry.get("blackhole_protected"):
            node["blackhole_protected"] = True
        marker = entry.get("decision")
        if marker:
            node["decision"] = marker
            if len(decisions) < _TOPIC_THREAD_DECISION_CAP:
                decisions.append(
                    {
                        "ordinal": ordinal,
                        "record_id": entry.get("record_id"),
                        "marker": marker,
                        "event_at": entry.get("event_at"),
                    }
                )
        thread_items.append(node)

    thread: Dict[str, Any] = {
        "entity_ids": sorted(set(entities)),
        "stores": sorted(stores),
        "cross_source": len(stores) > 1,
        "items": thread_items,
        "item_count": len(thread_items),
        "undated_items": undated,
        "participants": roster,
        "participant_count": len(roster),
        "owner_participated": owner_participated,
        # An empty list is the answer "a thread, no identifiable decision" — it is the
        # shipped shape, not a missing field, so a consumer cannot read absence as
        # "not looked for".
        "decision_points": decisions,
    }
    packet["topic_thread"] = thread

    if ledger is None:
        return
    ledger.record(
        _N.STAGE_RETRIEVAL,
        "contributed",
        "topic_thread_lane",
        dropped=max(0, len(candidates) - len(ordered)),
        detail={
            "entities": len(entities),
            "candidates": len(candidates),
            "in_thread": len(thread_items),
            "undated": undated,
            "stores": sorted(stores),
            "participants": len(roster),
            "decisions": len(decisions),
        },
    )
    if len(stores) < 2:
        # THE HONEST SHAPE OF A ONE-STORE THREAD. `messages:read` names
        # `conversation_messages` and `ai_conversations:read` names `ai_chat_messages`;
        # no scope in the registry names both, so on today's grants this line fires on
        # every thread. That is the finding, not a defect in the assembly: the thread
        # spans exactly the stores the grant reaches, and it says which.
        ledger.record(
            _N.STAGE_RETRIEVAL,
            "scoped",
            "topic_thread_single_store",
            detail={
                "store": sorted(stores)[0] if stores else None,
                "scope_message_tables": sorted(message_tables),
            },
        )
    if not decisions:
        ledger.record(
            _N.STAGE_RETRIEVAL,
            "scoped",
            "topic_thread_no_decision",
            detail={"scanned": len(thread_items)},
        )
    if withheld:
        # Counted, not named. Safe to ledger — unlike the black hole, the existence of a
        # counterparty is not itself the protected fact here; the grantee already knows
        # the thread has participants because `participant_count` says so.
        ledger.record(
            _N.STAGE_DISCLOSURE,
            "dropped_items",
            "topic_thread_participants_withheld",
            dropped=withheld,
        )


# --- Q1: commitment tracking ---------------------------------------------------------
#
# "What did I say I'd do last week, and did I actually do it?"
#
# The engine answered that with two lists that have nothing to do with each other: goals
# out of `user_goals`, journal and message rows out of the scope routes, no join between
# them. Synthesis was then left to decide which rows were about which goal, and the only
# tool it has for that is wording — so it matched a goal to a row that sounded like it
# and reported progress nobody could check. That is the worst failure in the catalog. An
# empty answer costs the owner a question; a CONFIDENT WRONG one costs them the belief
# that they did something they did not.
#
# THE JOIN IS PER GOAL, NOT ONE BLENDED QUERY. Each stated goal is an ITEM: it has its own
# `record_id` (the message the owner stated it in) and, through `entity_mentions` on that
# record, its own entity ids. Evidence is retrieved against THOSE ids, so an evidence row
# is attached to a goal because the entity graph links them, never because the words
# rhyme. Every evidence entry names the record it rests on, which is what makes a progress
# claim checkable: the owner can open the row.
#
# "NO EVIDENCE FOUND" IS THE FEATURE, NOT THE FALLBACK. A goal with nothing behind it is
# reported with a `no_evidence` status and an `empty_cause` drawn from the same five-cause
# taxonomy the request-level ledger uses, so the answer says WHICH kind of nothing:
#
#   not_queried  — no evidence lane ran for this goal at all. Its statement resolved no
#                  entity (`commitment_goal_unresolved`), it carries no timestamp to
#                  order evidence against (`commitment_goal_undated`), or the grant names
#                  no store to look in (`commitment_scope_no_evidence_store`). This is
#                  emphatically NOT "we looked and found nothing", and the two must never
#                  collapse — one is a gap in the graph, the other is a fact about the
#                  owner's week.
#   store_empty  — the stores that would hold the evidence hold nothing at all, with the
#                  supply-state sub-cause (`no_source_connected` and friends) saying which
#                  kind of empty. "Connect a calendar", not "you did nothing".
#   no_match     — the lane ran against real stores and this goal's ids reached no row.
#                  The honest "you said this and I can find nothing".
#   scope_denied — candidates existed and a plane removed them. A goal whose evidence lane
#                  was VETOED is not a goal with no evidence, and this is the label that
#                  keeps them apart. Owner-only; see `_attach_commitment_report`.
#
# THE REPORT IS A PROJECTION OF `packet["summaries"]`, exactly as Q7's thread is. The lane
# below contributes its evidence rows to the packet like any other lane, and the report is
# assembled at the end of `retrieve()` by INTERSECTING the per-goal candidate sets with
# the summaries that survived the fusion cap, the black-hole exit policy and the request
# exclusions. A goal that did not itself survive gets no entry; an evidence row that did
# not survive is not evidence. So the join adds no plane of its own — it inherits every
# one, and severing any of them subtracts from the report without the report knowing the
# plane exists.
#
# The lane's own planes, which are the entity-thread lane's planes because they are the
# same code: `manifest.canonical_tables` bounds what may be scanned, `_list_canonical_rows`
# supplies rows already disclosed to the request's tier (never `CanonicalStore.get()`),
# `_blackhole_filter_thread_mentions` removes protected records from the mention set AT
# SOURCE, and `_entity_thread_entities` applies the is-self and selector rules.

#: Goals the join runs for. Past this the answer is a list, not an answer, and each goal
#: costs a mention join.
_COMMITMENT_GOAL_CAP = 6
#: Evidence rows retrieved per goal. Evidence is a citation, not a transcript — the point
#: is that the claim is checkable, and four records is enough to check.
_COMMITMENT_EVIDENCE_PER_GOAL_CAP = 4
#: Evidence rows the lane may contribute in total. Deliberately small: commitment evidence
#: is a joined minority lane beside the scope routes, never a replacement for them.
_COMMITMENT_EVIDENCE_CAP = 12
#: Distinct surfaces across all goals used to build the SQL prefilter. As on the entity
#: thread, surfaces bound work; the record-id sets decide membership.
_COMMITMENT_SURFACE_CAP = 16

#: The owner PLACING a commitment. Past tense and first person on purpose: "I'll ship it"
#: said now is not a thing to check progress against. Both auxiliaries are listed because
#: the catalog's own phrasing is "what did I SAY I'd do" — the past tense is carried by
#: "did", so requiring "said" here missed the exact question the mode is for.
_COMMITMENT_STATED_TERMS: Tuple[str, ...] = (
    "say i'd",
    "say i would",
    "say id ",
    "said i'd",
    "said i would",
    "said id ",
    "planned to",
    "promised",
    "committed to",
    "commitment",
    "meant to",
    "supposed to",
    "intended to",
    "told myself",
    "set out to",
)
#: The owner CHECKING it. Both halves are required (`_commitment_intent`), which is what
#: keeps "what are my goals" — a browse — out of this lane entirely.
#:
#: RETROSPECTIVE OR INTERROGATIVE ONLY. The bare infinitives of completion ("finish",
#: "complete", "get done", "stick to") were here first and were wrong: they are the words
#: a commitment is MADE of, so "remind me I said I'd finish the rewrite" satisfied both
#: halves and armed a progress lane on a request that was placing a goal, not auditing
#: one. Only the past tense and the question forms mean "and then what happened".
_COMMITMENT_FOLLOWTHROUGH_TERMS: Tuple[str, ...] = (
    "did i",
    "have i",
    "was i",
    "actually",
    "followed through",
    "got done",
    "finished",
    "completed",
    "progress",
    "made good on",
    "stuck to",
)


def _commitment_intent(query_text: str) -> bool:
    """Is this the commitment question, rather than a browse of the goal list?

    TWO markers are required, one from each half, because the cost of a false positive is
    paid in ranking: the lane contributes items to fusion, so every request it fires on
    that was not this question is a request whose answer got a little different for no
    reason. "What am I working on" must take the byte-identical path it took before, and
    with only one half required it would not — `_EXTRA_SURFACE_TERMS` already routes it to
    the goal lane and "working" would have been enough on its own.
    """
    blob = f" {str(query_text or '').lower()} "
    if not any(term in blob for term in _COMMITMENT_STATED_TERMS):
        return False
    return any(term in blob for term in _COMMITMENT_FOLLOWTHROUGH_TERMS)


def _goal_entity_ids(
    conn: Optional[Any],
    record_id: str,
    *,
    manifest: ScopeResolutionManifest,
) -> Tuple[List[str], Optional[str]]:
    """The entities the owner named IN the sentence that stated this goal.

    This is the goal's identity for the purposes of the join, and it is read off the
    EXISTING entity graph — `entity_mentions` keyed by the goal's own `record_id`, the
    same join the entity-thread lane makes. There is no second resolver here and there
    must never be one: a goal resolved by different rules than a query would attach
    evidence the rest of the pipeline cannot see, which is how a join starts lying.

    The ids are then put through `_entity_thread_entities`, so the is-self guard and the
    selector allow-list apply unchanged. Returns ``(entity_ids, refusal_slug)`` — a goal
    that resolves nothing says which kind of nothing rather than silently contributing.
    """
    if conn is None or not record_id:
        return [], "commitment_goal_unresolved"
    try:
        rows = conn.execute(
            "SELECT DISTINCT entity_id FROM entity_mentions WHERE record_id = ?",
            (record_id,),
        ).fetchall()
    except Exception as exc:  # noqa: BLE001 — no mention table → no join, not a failure
        _note_lane_fault("commitment_goal_entities", exc)
        logger.debug("commitment goal entity lookup unavailable: %s", exc)
        return [], "commitment_goal_unresolved"
    linked = [{"entity_id": str(r[0])} for r in rows if str(r[0] or "").strip()]
    if not linked:
        return [], "commitment_goal_unresolved"
    kept, _skipped = _entity_thread_entities(conn, linked, manifest=manifest)
    if not kept:
        return [], "commitment_goal_unresolved"
    return kept, None


def _load_commitment_evidence_items(
    *,
    manifest: ScopeResolutionManifest,
    adapters: AdapterBundle,
    conn: Optional[Any],
    goal_items: List[Dict[str, Any]],
    query_text: str,
    source_ids: List[str],
    disclosure_tier: str,
    first_person: bool,
    belief_intent: bool,
    exposure_visible: bool,
    plan=None,
    ledger: Optional[Any] = None,
    sink: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Retrieve evidence for each stated goal, against that goal's own ids.

    One pass per scanned table over rows `_list_canonical_rows` has already disclosed,
    with the per-goal record-id sets deciding which goal (if any) each row is evidence
    for. A row may be evidence for more than one goal; it enters the packet once.

    EVIDENCE FOLLOWS THE COMMITMENT. A row dated before the goal was stated is not
    evidence that the owner did it, so the window is `[stated_at, ∞)` per goal and a goal
    with no timestamp gets no evidence lane at all rather than an unordered one. This is
    the single rule that stops the join re-creating, with ids instead of wording, the
    "sounds related, must be progress" error it exists to fix.
    """
    tables = [str(t) for t in (manifest.canonical_tables or [])]
    goals = [g for g in (goal_items or []) if str(g.get("goal_id") or "").strip()]
    goals = goals[:_COMMITMENT_GOAL_CAP]
    if sink is not None:
        sink["active"] = True
        sink["tables"] = list(tables)
        sink["goals"] = {}
    if not goals or conn is None:
        return []

    owner_view = str(disclosure_tier or "") == "owner_raw"

    # 1. Resolve every goal to its own ids first, so the per-goal refusals are recorded
    #    even on a grant that names no store to search.
    resolved: List[Dict[str, Any]] = []
    for goal in goals:
        goal_id = str(goal.get("goal_id"))
        record_id = str(goal.get("record_id") or "").strip()
        stated_at = str(goal.get("event_at") or "").strip()
        state: Dict[str, Any] = {
            "goal_id": goal_id,
            "record_id": record_id,
            "source_id": goal.get("source_id"),
            "stated_at": stated_at,
            "entity_ids": [],
            "unresolved_reason": None,
            "candidates": {},
            "reached": 0,
        }
        if sink is not None:
            sink["goals"][goal_id] = state
        if not tables:
            state["unresolved_reason"] = "commitment_scope_no_evidence_store"
            continue
        if not stated_at:
            # Undated: nothing to order evidence against. Reported, never guessed at.
            state["unresolved_reason"] = "commitment_goal_undated"
            continue
        entity_ids, refusal = _goal_entity_ids(conn, record_id, manifest=manifest)
        if refusal:
            state["unresolved_reason"] = refusal
            continue
        state["entity_ids"] = entity_ids
        resolved.append(state)

    if not resolved:
        return []

    # 2. The mention join, per goal, through the shipped helper — so the black hole runs
    #    at SOURCE on every goal's set independently and a protected record is never read.
    surfaces: List[str] = []
    seen_surface: Set[str] = set()
    wanted_by_table: Dict[str, Set[str]] = {}
    for state in resolved:
        by_table, untabled, goal_surfaces, entity_by_record = _entity_thread_mentions(
            conn, state["entity_ids"], tables=tables
        )
        by_table, untabled = _blackhole_filter_thread_mentions(
            by_table, untabled, conn=conn, owner_view=owner_view
        )
        # The goal's own record is not evidence of itself.
        own = str(state["record_id"] or "")
        state["_by_table"] = {t: {r for r in ids if r != own} for t, ids in by_table.items()}
        state["_untabled"] = {r for r in untabled if r != own}
        state["_entity_by_record"] = entity_by_record
        for table in tables:
            reach = set(state["_by_table"].get(table) or set()) | state["_untabled"]
            if reach:
                wanted_by_table.setdefault(table, set()).update(reach)
        for surface in goal_surfaces:
            if surface not in seen_surface and len(surfaces) < _COMMITMENT_SURFACE_CAP:
                seen_surface.add(surface)
                surfaces.append(surface)

    if not wanted_by_table:
        return []

    # 3. One disclosed scan per table, attributed back to whichever goals wanted the row.
    items: List[Dict[str, Any]] = []
    emitted: Set[str] = set()
    role_cache: Dict[str, Optional[bool]] = {}
    display_cache: Dict[str, str] = {}
    highlight_cache: Dict[str, str] = {}
    for table in tables:
        wanted = wanted_by_table.get(table) or set()
        if not wanted:
            continue
        rows: List[Dict[str, Any]] = []
        if surfaces:
            rows += _list_canonical_rows(
                adapters,
                table,
                source_ids=source_ids,
                limit=_ENTITY_THREAD_SCAN_LIMIT,
                disclosure_tier=disclosure_tier,
                contains=surfaces,
            )
        rows += _list_canonical_rows(
            adapters,
            table,
            source_ids=source_ids,
            limit=_ENTITY_THREAD_SCAN_LIMIT,
            disclosure_tier=disclosure_tier,
        )
        seen_row: Set[str] = set()
        for row in rows:
            rid = str(row.get("record_id") or row.get("message_id") or "").strip()
            if not rid or rid not in wanted or rid in seen_row:
                continue
            seen_row.add(rid)
            event_at = str(row.get("event_at") or row.get("starts_at") or row.get("entry_at") or "")
            # Which goals is this row evidence FOR? Both halves must hold: the goal's own
            # ids must reach the record, and the record must not predate the statement.
            for_goals = [
                state
                for state in resolved
                if rid in (set(state["_by_table"].get(table) or set()) | state["_untabled"])
                and event_at
                and event_at >= str(state["stated_at"])
                and len(state["candidates"]) < _COMMITMENT_EVIDENCE_PER_GOAL_CAP
            ]
            if not for_goals:
                continue
            item = _canonical_row_to_item(
                table,
                row,
                manifest=manifest,
                query_text=query_text,
                conn=conn,
                first_person=first_person,
                belief_intent=belief_intent,
                exposure_visible=exposure_visible,
                role_cache=role_cache,
                display_cache=display_cache,
                highlight_cache=highlight_cache,
                retrieval_source=f"commitment_evidence:{table}",
                disclosure_tier=disclosure_tier,
            )
            if item is None:
                continue
            # The keys the exclusion filter matches on, set for the same reason the
            # entity-thread lane sets them: "…but nothing about X" has to be able to
            # reach a row that arrived because of X, however it arrived.
            item["canonical_table"] = table
            entity_id = None
            for state in for_goals:
                entity_id = entity_id or state["_entity_by_record"].get(rid)
                state["candidates"][rid] = {
                    "record_id": rid,
                    "canonical_table": table,
                    "event_at": event_at,
                    "entity_id": state["_entity_by_record"].get(rid),
                }
                state["reached"] += 1
            if entity_id:
                item["entity_id"] = entity_id
            if rid not in emitted and len(items) < _COMMITMENT_EVIDENCE_CAP:
                emitted.add(rid)
                items.append(item)

    if ledger is not None:
        ledger.record(
            _N.STAGE_RETRIEVAL,
            "contributed",
            "commitment_evidence_lane",
            dropped=max(0, sum(s["reached"] for s in resolved) - len(items)),
            detail={
                "goals": len(goals),
                "goals_joined": len(resolved),
                "contributed": len(items),
                "tables": sorted(wanted_by_table),
            },
        )
    return items


def _attach_commitment_report(
    packet: Dict[str, Any],
    sink: Optional[Dict[str, Any]],
    *,
    conn: Optional[Any],
    adapters: AdapterBundle,
    manifest: ScopeResolutionManifest,
    disclosure_tier: str,
    installed_source_ids: Optional[List[str]] = None,
    ledger: Optional[Any] = None,
) -> None:
    """Answer PER GOAL over the rows the packet actually kept, and attach it.

    Called at the END of `retrieve()`, beside `_attach_topic_thread` and for the same
    reason: every subtraction the packet is going to suffer has already happened to the
    set this reads. A goal whose own row did not survive gets no entry at all; an evidence
    record that did not survive is not evidence. That intersection IS the privacy
    argument — the report cannot name a record the answer does not already carry.

    ENTITY IDS ARE OWNER-ONLY, everywhere in this block. The entity lane has already
    leaked existence once by handing a grantee the `entity_id`, `record_id`, table and
    timestamp of a black-holed subject, and a per-goal report is a denser version of
    exactly that shape. Records and timestamps here are safe because they are already in
    `summaries`; the entity ids are not, because nothing else in the packet published
    them. Grantees get `entity_count`, on the same "named for the owner, counted for
    everyone else" rule the thread's participant roster runs on.
    """
    if not isinstance(sink, dict) or not sink.get("active"):
        return
    states = list((sink.get("goals") or {}).values())
    if not states:
        return
    summaries = packet.get("summaries")
    if not isinstance(summaries, list):
        return

    owner_view = str(disclosure_tier or "") == "owner_raw"
    surviving: Set[str] = {
        str(item.get("record_id")).strip()
        for item in summaries
        if str(item.get("record_id") or "").strip()
    }
    # Was an exclusion actually enforced on this packet? It is the one removal a goal may
    # be told about by name: the requester wrote it, so reporting it discloses nothing
    # they did not already say. Every other removal is reported as absence.
    excluded = bool((packet.get("exclusion") or {}).get("enforced"))
    stores_empty: Optional[bool] = None

    goals_out: List[Dict[str, Any]] = []
    with_evidence = 0
    unresolved = 0
    withheld = 0
    for state in states:
        if str(state.get("record_id") or "").strip() not in surviving:
            # The goal itself did not survive to the answer. Reporting on it would be the
            # report reaching around the plane that removed it.
            continue
        candidates: Dict[str, Any] = dict(state.get("candidates") or {})
        evidence = [c for rid, c in candidates.items() if rid in surviving]
        evidence.sort(key=lambda c: str(c.get("event_at") or ""))

        entry: Dict[str, Any] = {
            "goal_id": state.get("goal_id"),
            "record_id": state.get("record_id"),
            "stated_at": state.get("stated_at") or None,
            "entity_count": len(state.get("entity_ids") or []),
        }
        if owner_view and state.get("entity_ids"):
            entry["entity_ids"] = sorted(set(state["entity_ids"]))

        if evidence:
            with_evidence += 1
            entry["status"] = "evidence_found"
            # `evidence_records`, NOT `evidence`. The bare key is in
            # FORBIDDEN_ARTIFACT_KEYS and `validate_public_result` walks the payload
            # RECURSIVELY, so naming it `evidence` killed every turn that kept a goal
            # — the whole turn, at pipeline.py's unguarded validate call. The ban is
            # aimed at internal evidence BLOBS (raw rows, prompts, vectors); this list
            # is pointers — record ids, tables and timestamps already carried in
            # `summaries` beside it. Keep it pointer-shaped and keep the name distinct.
            entry["evidence_records"] = [
                {
                    "record_id": c["record_id"],
                    "canonical_table": c["canonical_table"],
                    "event_at": c["event_at"] or None,
                    **({"entity_id": c["entity_id"]} if owner_view and c.get("entity_id") else {}),
                }
                for c in evidence
            ]
            entry["evidence_count"] = len(evidence)
            goals_out.append(entry)
            continue

        # --- no evidence. Say which kind of nothing. -------------------------------
        entry["status"] = "no_evidence"
        entry["evidence_records"] = []
        entry["evidence_count"] = 0
        refusal = state.get("unresolved_reason")
        if refusal:
            unresolved += 1
            entry["empty_cause"] = _N.CAUSE_NOT_QUERIED
            entry["empty_reason"] = refusal
        elif candidates and excluded and owner_view:
            # THE VETOED LANE. Candidates were reached and a plane took them away. This is
            # not the same statement as "I looked and there is nothing", and collapsing
            # the two would tell the owner their week was empty when their own exclusion
            # emptied it. Owner-only: for a grantee the same line is a receipt that the
            # goal has evidence they are not being given.
            withheld += 1
            entry["empty_cause"] = _N.CAUSE_SCOPE_DENIED
            entry["empty_reason"] = "commitment_evidence_withheld"
        elif candidates:
            # Reached, then lost to a cap or a filter this block cannot name. Honest
            # about the difference between "there is nothing" and "nothing of it is in
            # this answer" without claiming a denial it cannot evidence.
            entry["empty_cause"] = _N.CAUSE_NO_MATCH
            entry["empty_reason"] = "commitment_evidence_not_in_answer"
        else:
            if stores_empty is None:
                stores_empty = _scope_stores_are_empty(conn, manifest)
            if stores_empty is True:
                entry["empty_cause"] = _N.CAUSE_STORE_EMPTY
                entry["empty_reason"] = (
                    _scope_supply_state(conn, manifest, installed_source_ids)
                    or "scope_stores_hold_no_rows"
                )
            else:
                entry["empty_cause"] = _N.CAUSE_NO_MATCH
                entry["empty_reason"] = "commitment_no_evidence_matched"
        goals_out.append(entry)

    if not goals_out:
        return

    packet["commitment_report"] = {
        "goals": goals_out,
        "goal_count": len(goals_out),
        "goals_with_evidence": with_evidence,
        "goals_without_evidence": len(goals_out) - with_evidence,
        "stores": sorted(str(t) for t in (sink.get("tables") or [])),
    }

    if ledger is None:
        return
    if not (sink.get("tables") or []):
        ledger.record(
            _N.STAGE_RETRIEVAL,
            "not_applied",
            "commitment_scope_no_evidence_store",
            detail={"goals": len(goals_out)},
        )
    if unresolved:
        # A COUNT OF GAPS IN THE GRAPH, not a statement about any subject. It says N of
        # the owner's own goals could not be joined at all — which is the finding this
        # mode is for, and is the same sentence on a node with no entity graph.
        ledger.record(
            _N.STAGE_RETRIEVAL,
            "scoped",
            "commitment_goal_unresolved",
            dropped=unresolved,
        )
    without = len(goals_out) - with_evidence
    if without:
        ledger.record(
            _N.STAGE_RETRIEVAL,
            "emptied",
            "commitment_no_evidence_matched",
            dropped=without,
            detail={"goals": len(goals_out), "with_evidence": with_evidence},
        )
    if withheld:
        # Owner-only by construction (`owner_view` above). For a grantee this line is the
        # receipt that discloses the evidence exists, which is the leak the entity lane
        # has already had once.
        ledger.record(
            _N.STAGE_DISCLOSURE,
            "dropped_items",
            "commitment_evidence_withheld",
            dropped=withheld,
        )


def _load_emotion_summary_items(
    conn: Optional[Any],
    *,
    limit: int = 8,
) -> List[Dict[str, Any]]:
    """Role-filtered emotion aggregate for mood/emotion asks (D1.8 wire).

    Same authorship filter as MCP message joins: keep ``authored`` /
    ``addressed`` / legacy NULL; drop ``observed`` (other people's affect).
    Returns at most one summary item plus optional per-label detail rows.
    """
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT emotion_label, COUNT(*) AS n, AVG(confidence) AS avg_conf
            FROM message_emotions
            WHERE emotion_label IS NOT NULL
              AND TRIM(emotion_label) != ''
              AND (role IS NULL OR role IN ('authored', 'addressed'))
            GROUP BY emotion_label
            ORDER BY n DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
    except Exception as exc:
        _note_lane_fault("emotions", exc)
        logger.debug("message_emotions load skipped: %s", exc)
        return []
    if not rows:
        return []
    parts = [
        f"{str(label)} ({int(n)})"
        for label, n, _avg in rows
        if label is not None
    ]
    if not parts:
        return []
    body = "Owner authored/addressed emotion signals: " + ", ".join(parts) + "."
    top_label = str(rows[0][0])
    top_n = int(rows[0][1] or 0)
    items: List[Dict[str, Any]] = [
        {
            "topic": "owner emotion signals",
            "summary_text": body,
            "emotion_label": top_label,
            "emotion_count": top_n,
            "relevance_score": 0.9,
            "retrieval_source": "message_emotions",
            "dimension": "wellbeing",
        }
    ]
    for label, n, avg_conf in rows[:3]:
        items.append(
            {
                "topic": f"emotion:{label}",
                "summary_text": f"Emotion signal {label}: {int(n)} messages"
                + (
                    f" (avg confidence {float(avg_conf):.2f})"
                    if isinstance(avg_conf, (int, float))
                    else ""
                ),
                "emotion_label": str(label),
                "emotion_count": int(n or 0),
                "relevance_score": 0.82,
                "retrieval_source": "message_emotions",
                "dimension": "wellbeing",
            }
        )
    return items


def _load_complexity_summary_items(conn: Optional[Any]) -> List[Dict[str, Any]]:
    """Latest cached complexity snapshot as summary items — the
    complexity:read scope's content (PLAN_COMPLEXITY_DATA_PAGE.md M3).
    Reads the derived complexity_snapshots cache only; never recomputes on
    the query path."""
    if conn is None:
        return []
    try:
        from ..features.complexity.store import load_latest_summary

        summary = load_latest_summary(conn)
    except Exception as exc:
        _note_lane_fault("complexity", exc)
        return []
    if not isinstance(summary, dict) or not summary:
        return []
    items: List[Dict[str, Any]] = []
    day = str(summary.get("computed_at") or "")[:10]
    readings = summary.get("readings") or {}

    def _score(key: str) -> Optional[float]:
        block = readings.get(key) or {}
        value = block.get("score")
        return float(value) if isinstance(value, (int, float)) else None

    focus = readings.get("current_focus") or summary.get("focus_index") or {}
    parts = [f"Structure readings {day}".strip()]
    scores = []
    for key, label in (
        ("current_focus", "focus"),
        ("structural_clarity", "structural clarity"),
        ("information_breadth", "information breadth"),
        ("pipeline_confidence", "pipeline confidence"),
    ):
        value = _score(key)
        if value is not None:
            scores.append(f"{label} {value:.0f}/100")
    if scores:
        parts.append(", ".join(scores))
    baseline = (focus.get("baseline") or {}) if isinstance(focus, dict) else {}
    if baseline.get("status") == "ok" and isinstance(baseline.get("percentile"), (int, float)):
        parts.append(f"focus at p{int(baseline['percentile'] * 100)} of the trailing 12 weeks")
    interpretation = str(focus.get("interpretation") or "").strip()
    if interpretation:
        parts.append(interpretation)
    text = ". ".join(part for part in parts if part)
    items.append({
        "topic": f"Structure readings {day}".strip(),
        "summary_text": text,
        "record_id": "complexity:summary_latest",
        "retrieval_source": "complexity_summary",
    })

    threads = summary.get("influence_threads") or []
    lines = []
    for thread in threads[:5]:
        if not isinstance(thread, dict):
            continue
        status = str(thread.get("epistemic_status") or "").replace("_", " ")
        lines.append(
            f"{thread.get('source_label')} → {thread.get('target_label')}"
            + (f" ({status})" if status else "")
        )
    if lines:
        items.append({
            "topic": "Influence threads",
            "summary_text": "Influence threads: " + "; ".join(lines),
            "record_id": "complexity:influence_latest",
            "retrieval_source": "complexity_influence",
        })
    return items


#: One `attention_summary` and one `interest_profile` per day, so a window's day
#: count doubles into the number of objects that answer it.
_ATTENTION_OBJECTS_PER_DAY = 2

#: Days a windowed fetch will reach back for. A window is a request for its days,
#: but an unbounded one would put a year of digests into a single summary payload;
#: past this the newest days inside the window answer.
_ATTENTION_WINDOW_FETCH_DAYS_CAP = 31

#: `substr(object_key, -10)` on a dated key. The loader already SORTS on this
#: expression, so windowing on it cannot disagree with the order it serves in.
_ATTENTION_DAY_GLOB = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"


def _attention_window_fetch_limit(window: Optional[DerivedWindow], default_limit: int) -> int:
    """Row budget wide enough to hold every day a resolved window asks for.

    The default of ten objects is five days — right for "what did I miss yesterday",
    and silently wrong for a week's report, which is the shape that found this.
    """
    if window is None or not window.resolved:
        return default_limit
    try:
        start = datetime.strptime(str(window.start)[:10], "%Y-%m-%d").date()
        end = datetime.strptime(str(window.end)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return default_limit
    days = (end - start).days + 1
    if days < 1:
        return default_limit
    return max(default_limit, min(days, _ATTENTION_WINDOW_FETCH_DAYS_CAP) * _ATTENTION_OBJECTS_PER_DAY)


def _attention_digest_visible(
    object_type: str,
    payload: Dict[str, Any],
    disclosure_tier: str,
    manifest: Optional[ScopeResolutionManifest],
) -> bool:
    """May this tier read this triage object? The rule every derived object on this path follows.

    `features/triage/daily.py` builds a digest out of the related rows themselves: a
    message's first 80 characters, a journal entry's place and people, a location's
    place name, an AI chat's opening. It says so on every object it writes
    (`disclosure: owner_only`), and `_fact_disclosure_allowed` keeps an owner-only object
    at the owner's tier unless the scope declares the grant for it. This lane never
    asked, so an `attention:read` grantee read raw message text. No manifest below the
    owner's tier means nothing can be shown to be allowed.
    """
    if str(disclosure_tier or "") == "owner_raw":
        return True
    if manifest is None:
        return False
    return _fact_disclosure_allowed(
        {"disclosure": payload.get("disclosure"), "object_type": object_type},
        disclosure_tier,
        manifest,
    )


def _count_attention_summary_items(
    conn: Optional[Any],
    *,
    disclosure_tier: str = "owner_raw",
    manifest: Optional[ScopeResolutionManifest] = None,
) -> int:
    """How many triage digests this node holds that this tier may read, ignoring any window.

    Only ever asked when a windowed fetch came back empty, and only to tell
    "the triage has nothing in your window" apart from "this node runs no triage".
    The count leaves the node in the narrowing ledger, so below the owner's tier it
    counts only what that tier may read: a count of withheld digests is a receipt.
    """
    if conn is None:
        return 0
    where = (
        "FROM signal_objects WHERE signal_dimension='interests' AND valid_to IS NULL "
        "AND object_type IN ('attention_summary','interest_profile')"
    )
    try:
        if str(disclosure_tier or "") == "owner_raw":
            row = conn.execute(f"SELECT count(*) {where}").fetchone()
            return int(row[0]) if row else 0
        rows = conn.execute(f"SELECT object_type, payload_json {where}").fetchall()
    except Exception:
        return 0
    visible = 0
    for otype, payload_json in rows:
        try:
            payload = json.loads(payload_json or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and _attention_digest_visible(otype, payload, disclosure_tier, manifest):
            visible += 1
    return visible


def _load_attention_summary_items(
    conn: Optional[Any],
    limit: int = 10,
    *,
    window: Optional[DerivedWindow] = None,
    disclosure_tier: str = "owner_raw",
    manifest: Optional[ScopeResolutionManifest] = None,
) -> List[Dict[str, Any]]:
    """Attention-triage objects (daily digests + interest profiles) as summary items —
    the attention:read scope's primary content (PLAN_ATTENTION_TRIAGE.md M2). The
    attention_summary payload already enforces the silence invariant (no discard
    references), so shaping is safe.

    A resolved ``window`` selects the days IN SQL. It used to be applied afterwards, by
    `_attention_items_in_window`, to whatever the newest-ten happened to be: a report
    for Aug 11-16 asked on Aug 21 fetched Aug 17-21, dropped all of it, and said the
    window held no triage — while the node held a digest for every day of it. Filtering
    a fixed page is not the same as asking for the days, and the difference is invisible
    downstream: the empty and the ledger line both look exactly like a quiet week.

    Undated keys are selected whatever the window, matching the rule
    `_attention_items_in_window` documents — evidence must not vanish on a formatting
    accident.
    """
    if conn is None:
        return []
    sql = (
        "SELECT object_type, object_key, payload_json FROM signal_objects "
        "WHERE signal_dimension='interests' AND valid_to IS NULL "
        "AND object_type IN ('attention_summary','interest_profile')"
    )
    params: List[Any] = []
    if window is not None and window.resolved:
        sql += (
            " AND (substr(object_key, -10) BETWEEN ? AND ?"
            f" OR substr(object_key, -10) NOT GLOB '{_ATTENTION_DAY_GLOB}')"
        )
        params.extend([str(window.start)[:10], str(window.end)[:10]])
    sql += " ORDER BY substr(object_key, -10) DESC, object_type ASC LIMIT ?"
    params.append(_attention_window_fetch_limit(window, limit))
    try:
        rows = conn.execute(sql, tuple(params)).fetchall()
    except Exception as exc:
        _note_lane_fault("attention", exc)
        return []
    items: List[Dict[str, Any]] = []
    for otype, okey, payload_json in rows:
        try:
            payload = json.loads(payload_json or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict) or not _attention_digest_visible(otype, payload, disclosure_tier, manifest):
            continue
        day = payload.get("day") or payload.get("asof") or str(okey).split(":")[-1]
        if otype == "attention_summary":
            valid = payload.get("movers_valid")
            if valid:
                movers = ", ".join(str(v) for v in valid[:3])
            else:
                movers = ", ".join(str(v) for v, _c in (payload.get("movers") or [])[:3])
            surface = "; ".join(
                str(s.get("title") or "") for s in (payload.get("surface") or [])[:3])
            distraction = "; ".join(
                f"{d.get('group')} x{d.get('count')}"
                for d in (payload.get("distraction_patterns") or [])[:3])
            pctl = payload.get("day_kl_percentile")
            surprise = (f"surprise p{int(pctl * 100)}" if isinstance(pctl, (int, float))
                        else f"KL={payload.get('day_kl')}")
            parts = [f"Attention digest {day} ({surprise})"]
            if movers:
                # A surprise is an event, not a state: narrators were re-telling
                # a days-old spike in the present tense because the movers list
                # carried no date of its own. Age is computed at query time so
                # the qualifier stays true however long the object is served.
                age = None
                try:
                    age = (datetime.now(timezone.utc).date()
                           - datetime.strptime(str(day)[:10], "%Y-%m-%d").date()).days
                except ValueError:
                    pass
                when = (f"on {day}" if age is None
                        else "today" if age <= 0
                        else "yesterday" if age == 1
                        else f"on {day}, {age} days ago — not current")
                parts.append(f"surprise movers ({when}): {movers}")
            if surface:
                parts.append(f"missed-but-matters: {surface}")
            if distraction:
                parts.append(f"distraction patterns: {distraction}")
            text = ". ".join(parts)
        else:
            top = ", ".join(str(v) for v, _c in (payload.get("top_vocab") or [])[:6])
            text = f"Interest profile {day}: top interests {top}"
        items.append({
            "topic": text.split(" (KL", 1)[0].split(": top", 1)[0],
            "summary_text": text,
            "record_id": okey,
            "retrieval_source": otype,
        })
    return items


# Intent → time-objects routing (minimal-disclosure pass): a grantee's summary
# answer carries only the layers their question is about. No keyword match ⇒
# the compact availability digest alone — never the full bundle by default.
_TIME_ASPECT_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    # "meet"/"meeting" is deliberately absent: it appears in load and
    # commitment questions constantly and would drag the digest into every
    # answer, defeating intent-proportionality.
    "availability_summary": (
        "free", "open", "window", "availab", "slot", "space", "spot",
        "minute", "session", "call",
    ),
    "flex_windows": (
        "negotiab", "flex", "mov", "shift", "reschedul", "conditional",
        "give", "immovable", "soft", "earlier", "run past",
    ),
    "meeting_load_band": (
        "load", "busy hours", "bandwidth", "capacity", "heavy", "light",
        "how busy", "hours",
    ),
    "routine_confidence": (
        "rhythm", "active", "responsive", "routine", "predictab", "habit",
        "pattern", "morning", "evening", "night", "usually",
    ),
    "Commitment": (
        "commitment", "recurring", "standing", "weekly", "collide",
    ),
}


def _time_aspects_for_query(query_text: str) -> set:
    lowered = str(query_text or "").lower()
    wanted = {
        otype
        for otype, keywords in _TIME_ASPECT_KEYWORDS.items()
        if any(k in lowered for k in keywords)
    }
    return wanted or {"availability_summary"}


def _load_time_summary_items(
    conn: Optional[Any], query_text: str = "", limit: int = 8
) -> List[Dict[str, Any]]:
    """Derived time-dimension objects as summary items — the availability:read
    scope's negotiability layer (PLAN_TIME_SIGNAL_UPGRADE M3). Payloads are
    title/attendee-free by construction; raw movability scores stay owner-side,
    only bands are phrased here. Items are filtered to the ASPECT the query is
    about (minimal disclosure): a load question never also reveals commitments."""
    if conn is None:
        return []
    wanted = _time_aspects_for_query(query_text)
    object_types = sorted(wanted - {"Commitment"})
    if not object_types and "Commitment" not in wanted:
        return []
    rows = []
    if object_types:
        placeholders = ",".join("?" for _ in object_types)
        try:
            rows = conn.execute(
                "SELECT object_type, object_key, payload_json FROM signal_objects "
                "WHERE signal_dimension='time' AND valid_to IS NULL "
                f"AND object_type IN ({placeholders}) "
                "ORDER BY object_type ASC LIMIT ?",
                (*object_types, limit),
            ).fetchall()
        except Exception as exc:
            _note_lane_fault("time", exc)
            return []
    items: List[Dict[str, Any]] = []
    for otype, okey, payload_json in rows:
        try:
            payload = json.loads(payload_json or "{}")
        except (TypeError, ValueError):
            continue
        if otype == "availability_summary":
            text = str(payload.get("summary_text") or "")
        elif otype == "meeting_load_band":
            text = (
                f"Meeting load ({payload.get('band')}): "
                f"{payload.get('busy_hours_7d')} busy hours in the last 7 days; "
                f"{payload.get('soft_count')} of "
                f"{int(payload.get('hard_count') or 0) + int(payload.get('soft_count') or 0)} "
                "blocks negotiable"
            )
        elif otype == "flex_windows":
            windows = payload.get("windows") or []
            spans = "; ".join(
                f"{w.get('start')} — {w.get('end')} ({w.get('negotiability')}; "
                f"soft shoulders {(w.get('flex_before') or {}).get('start')} → "
                f"{(w.get('flex_after') or {}).get('end')})"
                for w in windows[:4]
                if isinstance(w, dict)
            )
            text = f"Conditionally available (negotiable busy time): {spans}"
        else:
            bands = "; ".join(
                f"{b.get('day_of_week')} {b.get('time_band')} ({b.get('dominant_kind')})"
                for b in (payload.get("top_bands") or [])[:3]
                if isinstance(b, dict)
            )
            text = (
                f"Activity rhythm (confidence {payload.get('confidence')}): "
                f"typically active {bands}" if bands else ""
            )
        if not text:
            continue
        items.append({
            "topic": text.split(":", 1)[0],
            "summary_text": text,
            "record_id": f"{otype}:{okey}",
            "retrieval_source": otype,
        })
    commitment_rows = []
    if "Commitment" in wanted:
        try:
            commitment_rows = conn.execute(
                "SELECT object_key, payload_json FROM signal_objects "
                "WHERE signal_dimension='time' AND valid_to IS NULL "
                "AND object_type='Commitment' ORDER BY object_key LIMIT 6",
            ).fetchall()
        except Exception:
            commitment_rows = []
    if commitment_rows:
        parts = []
        for okey, payload_json in commitment_rows:
            try:
                payload = json.loads(payload_json or "{}")
            except (TypeError, ValueError):
                continue
            parts.append(
                f"{payload.get('day_of_week')} {payload.get('start_clock')} "
                f"({payload.get('kind')}, {payload.get('movability_band') or 'unknown'}, "
                f"~{payload.get('load_weight')}h/wk)"
            )
        if parts:
            text = "Recurring commitments: " + "; ".join(parts)
            items.append({
                "topic": "Recurring commitments",
                "summary_text": text,
                "record_id": "Commitment:rollup",
                "retrieval_source": "Commitment",
            })
    return items


def _availability_band(conn: Optional[Any], query_text: str) -> Optional[Dict[str, Any]]:
    """Minimum-disclosure availability verdict for inference mode: one band,
    one confidence — target window in, band out (PLAN_TIME_SIGNAL_UPGRADE §
    minimal-disclosure pass). Bands: overlap_found | negotiable_overlap |
    no_overlap | unknown. Nothing else crosses."""
    if conn is None:
        return None
    try:
        from ..features.fit.evaluator import evaluate_opportunity

        hints = _iso_date_hints(query_text or "")
        context = {"target_window_start": hints[0]} if hints else {}
        result = evaluate_opportunity(conn, "schedule_meeting", context=context)
    except Exception:
        return None
    timing = next(
        (f for f in result.get("facet_results") or [] if f.get("facet_id") == "timing_feasibility"),
        None,
    )
    if not timing:
        return None
    return {
        "band": str(timing.get("public_band") or "unknown"),
        "confidence": float(timing.get("confidence") or 0.0),
    }


def _load_brief_summary_items(
    dimensions: List[str], *, conn: Optional[Any] = None
) -> List[Dict[str, Any]]:
    try:
        if conn is None:
            from ..core.state import get_db_connection

            conn = get_db_connection()
        if conn is None:
            return []
        items: List[Dict[str, Any]] = []
        for dim in dimensions:
            dim_key = str(dim or "").strip().lower()
            if not dim_key:
                continue
            row = conn.execute(
                "SELECT markdown_body FROM signal_dimension_briefs WHERE signal_dimension=?",
                (dim_key,),
            ).fetchone()
            if not row or not row[0]:
                continue
            text = str(row[0])[:2500]
            items.append(
                {
                    "topic": f"{dim_key} brief",
                    "summary_text": text,
                    "dimension": dim_key,
                    "relevance_score": 0.82,
                    "retrieval_source": "dimension_brief",
                }
            )
        return items
    except Exception as exc:
        _note_lane_fault("briefs", exc)
        logger.debug("dimension brief load skipped: %s", exc)
        return []


def _mode_allowed(requested: AccessMode, ceiling: str) -> bool:
    req_rank = MODE_RANK.get(str(requested))
    if req_rank is None:
        return False
    return req_rank <= MODE_RANK.get(str(ceiling), MODE_RANK["inference"])


def _strip_forbidden(data: Any, forbidden: List[str]) -> Any:
    if isinstance(data, dict):
        out = {}
        for k, v in data.items():
            if k in forbidden or any(f in k for f in forbidden):
                continue
            out[k] = _strip_forbidden(v, forbidden)
        return out
    if isinstance(data, list):
        return [_strip_forbidden(item, forbidden) for item in data]
    return data


def _query_tokens(query_text: str) -> List[str]:
    stop = frozenset(
        {
            "the",
            "for",
            "what",
            "who",
            "whom",
            "how",
            "any",
            "are",
            "was",
            "did",
            "has",
            "have",
            "this",
            "that",
            "with",
            "from",
            "about",
            "when",
            "where",
            "give",
            "name",
            "one",
            "line",
            "mid",
            "day",
            "free",
            "busy",
            "can",
            "you",
            "their",
            "them",
            "there",
            "and",
            "not",
            "based",
            "into",
            "without",
            # query framing — never content
            "which",
            "does",
            "show",
            "find",
            "tell",
            "know",
            # framing adverbs ("what do I actually think") — emphasis, never
            # content; as rare tokens they vetoed answerable first-person asks
            "actually",
            "really",
            "truly",
            "most",
            "often",
            "usually",
            "typically",
            "involving",
            "list",
            "whats",
            "record",
            "records",
            "long",
            "much",
            "many",
            "time",
            "say",
            "says",
            "everything",
            "anything",
            "something",
            "stuff",
            "year",
            "years",
            # answer-shape words: they describe the KIND of aggregate wanted,
            # never row content — derived layers answer them without containing
            # them ('cadence' df 1 in a corpus whose stat tags say "every 5.8 h")
            "cadence",
            "frequency",
            "frequently",
            "rhythm",
            "pattern",
            "patterns",
            "habit",
            "habits",
            "routine",
            "routines",
            "trend",
            "trends",
            "average",
            "typical",
            # "what did I TAKE AWAY / my TAKEAWAY from my READING" — the framing
            # of a recall ask, never row content. A highlight span ("copper still
            # method") never contains these words, so as rare tokens (df ≤ 2)
            # they vetoed an answerable browser-highlight ask (IMB9). Stoplisting
            # them here removes them from residual/rare entirely; the real
            # content tokens ("fermentation", "methods") still match rows.
            "take",
            "takes",
            "took",
            "taken",
            "taking",
            "away",
            "takeaway",
            "takeaways",
            "reading",
            "read",
            "reads",
            # Work-phrasing leftovers after surface strip ("working toward",
            # "projects I'm focused on") — answer shape, never goal text.
            "toward",
            "towards",
            "focused",
            "focus",
        }
    )
    return [
        token
        for token in dict.fromkeys(re.findall(r"[a-z0-9]{3,}", (query_text or "").lower()))
        if token not in stop
    ] + _calendar_day_tokens(query_text)


def _calendar_day_tokens(query_text: str) -> List[str]:
    """Include short day numbers when a month name is present (e.g. March 13)."""
    text = query_text or ""
    if not re.search(
        r"\b(january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec)\b",
        text,
        re.I,
    ):
        return []
    return re.findall(r"\b(\d{1,2})\b", text)


def _filter_rows_by_query(rows: List[Dict[str, Any]], query_text: str) -> List[Dict[str, Any]]:
    tokens = _query_tokens(query_text)
    if not tokens:
        return rows
    matched: List[Dict[str, Any]] = []
    for row in rows:
        haystack = " ".join(
            str(row.get(field) or "")
            for field in (
                "content",
                "content_preview",
                "title",
                "text",
                "body",
                "description",
                "organization",
                "record_type",
                "display_name",
                "starts_at",
                "ends_at",
                "entry_at",
                "occurred_at",
                "place_name",
                "category",
                "amount",
                "mood_tag",
            )
        ).lower()
        if any(token in haystack for token in tokens):
            matched.append(row)
    if matched:
        return matched
    date_hints = _iso_date_hints(query_text)
    if date_hints:
        dated = [
            row
            for row in rows
            if any(
                hint in str(row.get("starts_at") or row.get("entry_at") or row.get("occurred_at") or "")
                for hint in date_hints
            )
        ]
        if dated:
            return dated
    return matched


_MONTHS = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}

#: Abbreviation → full name, so range parsing accepts either spelling. "may" has no
#: abbreviated form here because it has none in the wild; the spelled-out form is guarded
#: instead by `_may_is_month`, since "may" is also a common verb.
_MONTH_ALIASES = {name: name for name in _MONTHS}
_MONTH_ALIASES.update({
    "jan": "january", "feb": "february", "mar": "march", "apr": "april",
    "jun": "june", "jul": "july", "aug": "august", "sep": "september",
    "sept": "september", "oct": "october", "nov": "november", "dec": "december",
})


def _iso_date_hint(query_text: str) -> Optional[str]:
    hints = _iso_date_hints(query_text)
    return hints[0] if hints else None


#: A day range inside ONE month: "Aug 11–16", "August 11-16", "Aug 11 to 16".
#: Without this, only the first endpoint is found and `_explicit_time_range` — which
#: takes min/max of the hints — collapses to a single day while still returning a
#: perfectly valid-looking window. Observed 2026-08-17: "a work report for Aug 11–16,
#: 2026" searched Aug 11 alone and reported the rest of the week as unsynced. The
#: repeated-month ("Aug 11 to Aug 16") and cross-month ("Aug 28 - Sep 3") forms already
#: worked, which is what made the gap easy to miss: the failure needs the *compact*
#: spelling, which is also the one people reach for first.
_MONTH_NAME_RE = (
    r"january|february|march|april|may|june|july|august|september|october|november|"
    r"december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec"
)
_DAY_RANGE_RE = re.compile(
    rf"\b({_MONTH_NAME_RE})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?"
    r"\s*(?:-|--|–|—|to|through|thru|until|til|till)\s*"
    r"(\d{1,2})(?:st|nd|rd|th)?\b",
    re.I,
)

#: The day part following a month word: "11", "11th", "11-16", "11th to 16th".
#: Used only to skip past the day(s) so `_may_is_month` can look at what comes AFTER.
_DAY_PART_RE = re.compile(
    r"\.?\s+\d{1,2}(?P<ord1>st|nd|rd|th)?"
    r"(?:\s*(?:-|--|–|—|to|through|thru|until|til|till)\s*\d{1,2}(?P<ord2>st|nd|rd|th)?)?"
)
#: What makes a lowercase "may 11" a date rather than a modal verb plus a quantity:
#: a date-like comma ("may 11, 2026") or an adjacent year ("may 11 2026").
_MAY_DATE_CONTEXT_RE = re.compile(r"\s*,|\s*(?:of\s+)?20\d{2}\b", re.I)


def _may_is_month(token: str, text: str, token_end: int) -> bool:
    """Is this "may" the month, or the modal verb?

    "may" is the one month name that is also an everyday verb, so — unlike "march" or
    "august", which are rare enough as words that a following number settles it — a
    number is not evidence: "I may 11 times reconsider" is not a date. A false hint here
    is quiet, not loud: `_explicit_time_range` takes min/max of the hints, so the query
    still returns a well-formed window and simply looks like thin data (the same failure
    shape as the `Aug 11-16` range collapse). The *abbreviation* pattern in
    `_iso_date_hints` has always omitted "may" for this reason; this is that guard, made
    consistent.

    Anchored on the "may" token rather than on any one pattern's match, so `_DAY_RANGE_RE`
    and both single-date patterns necessarily agree: a range and its first endpoint can
    never disagree about whether "may" was a month.
    """
    if token.lower() != "may":
        return True
    if token[0] == "M":  # "May 11" — the capital is the writer disambiguating for us
        return True
    day_part = _DAY_PART_RE.match(text, token_end)
    if day_part is None:
        return False
    if day_part.group("ord1") or day_part.group("ord2"):  # "may 11th" is never a verb
        return True
    return _MAY_DATE_CONTEXT_RE.match(text, day_part.end()) is not None


def _iso_date_hints(query_text: str) -> List[str]:
    text = query_text or ""
    year_match = re.search(r"\b(20\d{2})\b", text)
    year = int(year_match.group(1)) if year_match else datetime.now(timezone.utc).year
    hints: List[str] = []

    def _add(month: int, day: int) -> None:
        try:
            datetime(year, month, day)  # "Feb 30" is not a date; drop it silently
        except ValueError:
            return
        iso = f"{year}-{month:02d}-{day:02d}"
        if iso not in hints:
            hints.append(iso)

    # Ranges first: both endpoints, so a same-month range spans instead of collapsing.
    for range_match in _DAY_RANGE_RE.finditer(text):
        if not _may_is_month(range_match.group(1), text, range_match.end(1)):
            continue
        month = _MONTHS[_MONTH_ALIASES[range_match.group(1).lower()]]
        _add(month, int(range_match.group(2)))
        _add(month, int(range_match.group(3)))

    for month_match in re.finditer(
        r"\b(january|february|march|april|may|june|july|august|september|october|november|december)"
        r"\s+(\d{1,2})(?:st|nd|rd|th)?\b",
        text,
        re.I,
    ):
        if not _may_is_month(month_match.group(1), text, month_match.end(1)):
            continue
        _add(_MONTHS[month_match.group(1).lower()], int(month_match.group(2)))
    # Abbreviated month + day ("Mar 13", "jan 5"). "may" has no abbreviation to list, so
    # this pattern needs no guard — see `_may_is_month`, which covers the spellings above.
    for abbrev_match in re.finditer(
        r"\b(jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b",
        text,
        re.I,
    ):
        month = _MONTHS[_MONTH_ALIASES[abbrev_match.group(1).lower()]]
        _add(month, int(abbrev_match.group(2)))
    for iso_match in re.finditer(r"\b(20\d{2})-(\d{2})-(\d{2})\b", text):
        iso = iso_match.group(0)
        if iso not in hints:
            hints.append(iso)
    # A bare day number without any month is ambiguous — return nothing rather
    # than guessing a month (the old behavior defaulted to March).
    # Document order, not sorted: `_iso_date_hint` (singular) hands hints[0] to the
    # meeting planner as a window start, so first-mentioned must stay first-mentioned.
    # `_explicit_time_range` sorts for itself when it needs min/max.
    return hints


def _human_date_from_iso(iso_ts: str) -> str:
    if not iso_ts:
        return ""
    match = re.match(r"(\d{4})-(\d{2})-(\d{2})", iso_ts)
    if not match:
        return ""
    year, month_num, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    month_names = {v: k for k, v in _MONTHS.items()}
    month_name = month_names.get(month_num, "")
    if not month_name:
        return ""
    return f"{month_name} {day}, {year}"


def _expand_calendar_week_context(
    rows: List[Dict[str, Any]], all_rows: List[Dict[str, Any]], query_text: str
) -> List[Dict[str, Any]]:
    lowered = (query_text or "").lower()
    if not rows or not any(token in lowered for token in ("week", "busy", "density", "compare", "consistent")):
        return rows
    seed_dates = {
        str(row.get("starts_at") or "")[:10]
        for row in rows
        if row.get("starts_at")
    }
    date_hints = set(_iso_date_hints(query_text))
    if any(token in lowered for token in ("compare", "versus", " vs ", "density")) and date_hints:
        seed_dates |= date_hints
    if not seed_dates:
        return rows
    expanded = list(rows)
    seen = {str(row.get("event_id") or row.get("record_id") or id(row)) for row in rows}
    for row in all_rows:
        row_key = str(row.get("event_id") or row.get("record_id") or id(row))
        if row_key in seen:
            continue
        starts = str(row.get("starts_at") or "")
        if starts[:10] in seed_dates:
            expanded.append(row)
            seen.add(row_key)
    return expanded


def _filter_calendar_rows(
    rows: List[Dict[str, Any]], query_text: str
) -> List[Dict[str, Any]]:
    """Date-aware calendar filter — handles compare/density queries with short day tokens."""
    date_hints = _iso_date_hints(query_text)
    if date_hints:
        dated = [
            row
            for row in rows
            if any(hint in str(row.get("starts_at") or "") for hint in date_hints)
        ]
        if dated:
            return _expand_calendar_week_context(dated, rows, query_text)
    filtered = _filter_rows_by_query(rows, query_text)
    if filtered:
        return _expand_calendar_week_context(filtered, rows, query_text)
    if date_hints:
        dated = [
            row
            for row in rows
            if any(hint in str(row.get("starts_at") or "") for hint in date_hints)
        ]
        if dated:
            return dated
    return filtered


def _vector_fetch_limit() -> int:
    """Hits fetched for the vector lane: its own 20, or the wider pool that
    TOPOS_EVIDENCE_SHAPING groups and cuts back to 20 (`evidence_shaping`)."""
    from ..features.signal.vector_settings import evidence_pool_limit, evidence_shaping_enabled

    return evidence_pool_limit() if evidence_shaping_enabled() else _SEMANTIC_HIT_LIMIT


def _semantic_hits(
    query_text: str,
    *,
    source_id: Optional[str] = None,
    limit: int = _SEMANTIC_HIT_LIMIT,
    time_range: Optional[Tuple[str, str]] = None,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    q = str(query_text or "").strip()
    if not q:
        return [], None
    try:
        from ..features.signal.service import get_signal_service

        result = get_signal_service().search_vectors(
            query=q,
            limit=limit,
            source_id=source_id,
            event_after=time_range[0] if time_range else None,
            event_before=time_range[1] if time_range else None,
        )
        hits: List[Dict[str, Any]] = []
        for item in result.get("items") or []:
            hits.append(
                {
                    "record_id": item.get("record_id"),
                    "text_preview": item.get("text_preview"),
                    # The indexed body, which is longer than the 200-char
                    # preview. This rebuild is an explicit allow-list, and
                    # omitting the key silently capped every vector and derived
                    # summary at the preview length — measured 2026-09-03: 45
                    # of 462 derived rows carried up to 850 characters of
                    # rendering that no answer could ever show.
                    "search_text": item.get("search_text"),
                    # The parent record's hash this chunk was embedded from: below the owner's tier
                    # `_index_hits_inside_grant` serves the stored text only while it still matches.
                    "content_hash": item.get("content_hash"),
                    "similarity": item.get("similarity"),
                    "source_id": item.get("source_id"),
                    "signal_dimension": item.get("signal_dimension"),
                    # Without the event time, vector items are exempt from
                    # recency decay by accident and undated at synthesis.
                    "event_at": item.get("event_at"),
                    # Derived signal objects share this index with raw records
                    # and are split out of it by record_type below. Dropping
                    # the type here is what would make the derived lane
                    # unreachable AFTER it was written — the exact
                    # written-but-never-read failure this lane was added to end.
                    "record_type": item.get("record_type"),
                    "object_type": item.get("object_type"),
                    "object_key": item.get("object_key"),
                    "title": item.get("title"),
                    "disclosure": item.get("disclosure"),
                    "person_name": item.get("person_name"),
                    "entity_id": item.get("entity_id"),
                    "predicate": item.get("predicate"),
                    "message_count": item.get("message_count"),
                }
            )
        return hits, result.get("error")
    except Exception as exc:
        _note_lane_fault("vector", exc)
        logger.debug("semantic vector search skipped: %s", exc)
        return [], str(exc)


def _strip_vector_keys(item: Dict[str, Any]) -> Dict[str, Any]:
    """Drop embedding-shaped keys before an item can enter a context packet.

    Even a null centroid_vector is a contract violation on the cross-user
    surface — the no-raw-vectors gate scans for vector-shaped keys, not just
    populated arrays.

    ``centroid_blob`` and any ``*_centroid`` are covered because entity
    mention-context centroids (PLAN_GRAPH_QUERY_AND_LATENT_EDGES §3.6) are
    vector-shaped under names that matched none of the older patterns.
    """
    return {
        k: v
        for k, v in item.items()
        if not (
            k.endswith("_vector")
            or k.endswith("_centroid")
            or k in ("embedding", "vector", "embedding_blob", "centroid", "centroid_blob")
        )
    }


def _load_ranked_clusters(
    query_text: str,
    *,
    limit: int = _CLUSTER_LIMIT,
    primary_dimensions: Optional[List[str]] = None,
    disclosure_tier: str = "owner_raw",
    manifest: Optional[ScopeResolutionManifest] = None,
    owner_mode: bool = False,
) -> List[Dict[str, Any]]:
    """Ranked clusters with the black-hole policy and the scope's sources applied to every exit.

    Wrapped rather than filtered inline for the same reason
    `_build_summary_items` is: the loader has four return paths (two early
    empties, query-ranked, size-ranked), and the packet attaches the result at
    two call sites. One choke point here is what makes a future fifth path
    impossible to leak through.
    """
    clusters = _load_ranked_clusters_unfiltered(
        query_text, limit=limit, primary_dimensions=primary_dimensions
    )
    clusters = _clusters_inside_scope_sources(
        clusters, manifest, disclosure_tier=disclosure_tier, owner_mode=owner_mode
    )
    return _blackhole_policy_for_clusters(
        clusters,
        conn=_cluster_policy_connection(),
        disclosure_tier=disclosure_tier,
    )


def _clusters_inside_scope_sources(
    clusters: List[Dict[str, Any]],
    manifest: Optional[ScopeResolutionManifest],
    *,
    disclosure_tier: str,
    owner_mode: bool = False,
) -> List[Dict[str, Any]]:
    """For anyone but the owner, a cluster only from the sources the scope covers.

    A cluster is chosen for a scope by its dimension label, and a dimension spans
    tables the scope does not: `memory` holds AI chats, coding sessions, messages and
    the journal alike. Its label is written from its members' words and its count is
    theirs, so a `messages:read` grantee was handed the themes of the owner's ChatGPT
    and Claude Code sessions, and an AI-chats grantee those of their texts. The cluster's
    `source_mix` says which sources its members came from; it is served only when every
    one of them is a source the scope declares (`default_source_ids`). A cluster with no
    recorded mix cannot be shown to be inside the grant and is withheld, as a brief is.
    A scope that grants the clusters themselves (`topic_clusters` among its tables)
    reads them as before: the cluster is then the granted object, not a summary of
    another scope's rows.
    """
    # The owner reads their own clusters across scopes at any tier: the same owner
    # capability that lifts the derived floor in `retrieve` (`request.owner_mode`).
    if owner_mode or str(disclosure_tier or "") == "owner_raw" or not clusters:
        return clusters
    if manifest is None:
        return []
    if "topic_clusters" in (manifest.canonical_tables or []):
        return clusters
    allowed = {str(s).strip() for s in (manifest.default_source_ids or []) if str(s).strip()}
    if not allowed:
        return []
    kept: List[Dict[str, Any]] = []
    for cluster in clusters:
        mix = cluster.get("source_mix")
        if not isinstance(mix, dict) or not mix:
            continue
        sources = {str(s).strip() for s, n in mix.items() if str(s).strip() and (n is None or n)}
        if sources and sources <= allowed:
            kept.append(cluster)
    return kept


def _cluster_policy_connection():
    try:
        from ..core.state import get_db_connection

        return get_db_connection()
    except Exception:  # noqa: BLE001
        return None


def _load_ranked_clusters_unfiltered(
    query_text: str,
    *,
    limit: int = _CLUSTER_LIMIT,
    primary_dimensions: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    try:
        from ..core.state import get_db_connection
        from ..features.signal.topic_clustering import (
            filter_clusters_by_dimensions,
            load_topic_clusters_for_query,
            rank_topic_clusters_for_query,
        )

        conn = get_db_connection()
        if conn is None:
            return []
        clusters = load_topic_clusters_for_query(conn, limit=50)
        clusters = filter_clusters_by_dimensions(clusters, primary_dimensions)
        if not clusters:
            return []
        query_vector = None
        if str(query_text or "").strip():
            from ..features.signal.topic_clustering import embed_query_text_for_ranking

            query_vector = embed_query_text_for_ranking(query_text)
            ranked_by_query = rank_topic_clusters_for_query(
                clusters,
                query_text,
                limit=limit,
                query_vector=query_vector,
            )
            return [_strip_vector_keys(c) for c in ranked_by_query]
        ranked = sorted(clusters, key=lambda c: int(c.get("member_count") or 0), reverse=True)
        return [_strip_vector_keys({**c, "relevance_score": 0.0}) for c in ranked[:limit]]
    except Exception as exc:
        _note_lane_fault("clusters", exc)
        logger.debug("topic cluster load skipped: %s", exc)
        return []


# Owner-only artifact classes and the manifest grant that unlocks each for
# non-owner tiers. Dense rollups (stats, dossiers) are computed unconditionally
# but packaged only where a scope explicitly asks for them.
_OWNER_ONLY_GRANTS = {
    "stat_insight": "stat_insights",
    "entity_dossier": "entity_dossiers",
    # A mention pointer is the entity plane's own artefact, shipped beside the
    # dossier line, so it rides the same grant. Without an entry here it would
    # fall to the default (`stat_insights`) and an unrelated grant would unlock it.
    "entity_mention": "entity_dossiers",
    "fact": "owner_facts",
    # The derived relationship graph rides the grant the relationship scope
    # already declares. Without an entry it would fall to the default
    # (`stat_insights`) and a spend-pattern grant would unlock who the owner is
    # close to — the same mis-binding the entity_mention note above records.
    "RelationshipEdge": "relationship_edges",
}


#: Object types that never leave the owner tier, whatever a scope grants and whatever their payload says: there is
#: no grant that unlocks them (an unlisted owner-only type would otherwise fall to `stat_insights`). `verified_claim`
#: is the owner's label of a claim the inbound truth lane found, often about a contact (DISCLOSURE_RULES DR-49).
#: `reflection_label` came from the reflection doors removed in 1.5.39 (owner decision G6): nothing writes it now,
#: but installed nodes still hold those objects, so it stays owner-only.
_NEVER_BELOW_OWNER = frozenset({"verified_claim", "reflection_label"})


def _fact_disclosure_allowed(
    fact: Dict[str, Any],
    disclosure_tier: str,
    manifest: ScopeResolutionManifest,
) -> bool:
    """Owner-only facts never leave the owner tier without an explicit grant."""
    if str(fact.get("object_type") or "") in _NEVER_BELOW_OWNER:
        return disclosure_tier == "owner_raw"
    if str(fact.get("disclosure") or "") != "owner_only":
        return True
    if disclosure_tier == "owner_raw":
        return True
    grant = _OWNER_ONLY_GRANTS.get(str(fact.get("object_type") or ""), "stat_insights")
    return grant in (manifest.signal_objects or [])


def _fact_class_allowed(
    fact: Dict[str, Any],
    manifest: ScopeResolutionManifest,
) -> bool:
    """G6: does this scope carry facts of this sensitivity class?

    `facts:read` and `facts_sensitive:read` exist only to split `standard` from
    `special`, and are identical in every other registry field. The split has to
    be read somewhere or the two are the same grant.

    A scope that declares no classes is unrestricted — that is every scope other
    than those two, and they carried facts before this gate existed. A fact with
    no `sensitivity` key predates the field (the legacy writers, see
    `facts_direct.py`) and is never `special`, so it is `standard`.
    """
    declared = [str(c).strip() for c in (manifest.fact_classes or []) if str(c).strip()]
    if not declared:
        return True
    cls = "special" if str(fact.get("sensitivity") or "").strip() == "special" else "standard"
    return cls in declared


def _fact_release_allowed(
    fact: Dict[str, Any],
    disclosure_tier: str,
    manifest: ScopeResolutionManifest,
) -> bool:
    """Both fact vetoes, in one place, so a lane cannot apply half of them.

    Disclosure and class are independent: `owner_only` asks whether the fact may
    leave the owner at all, and the class asks whether THIS grant is the one that
    carries it. The owner tier is exempt from the class gate for the same reason
    it is exempt from the disclosure gate — an owner asking their own node a
    health question through `facts:read` must still be answered.
    """
    if not _fact_disclosure_allowed(fact, disclosure_tier, manifest):
        return False
    if disclosure_tier == "owner_raw":
        return True
    return _fact_class_allowed(fact, manifest)


def _fact_valid_at(fact: Dict[str, Any], as_of: str) -> bool:
    """Did this fact's belief-validity window cover `as_of` (ISO date)?

    String comparison over ISO timestamps — same convention as
    FactStore.facts_for_subject(as_of=...). A bare date sorts before any
    same-day timestamp; the seeded chains keep a one-day buffer, so boundary
    days never decide a case."""
    valid_from = str(fact.get("valid_from") or "")
    valid_to = fact.get("valid_to")
    if valid_from and valid_from > as_of:
        return False
    return not valid_to or str(valid_to) > as_of


def _load_fact_store_items(
    conn,
    query_text: str,
    linked_entities: List[Dict[str, Any]],
    *,
    disclosure_tier: str,
    manifest: ScopeResolutionManifest,
    temporal_shift: Optional[str] = None,
    as_of: Optional[str] = None,
    include_packet_fields: bool = False,
    activity_time_range: Optional[Tuple[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Atomic facts: subject-first for linked entities, then token search.

    include_packet_fields — packet-resolution 'facts'/'facts_all' turns only: items
    additionally carry value/dates/altitude/pack/sensitivity so the inference packet
    can emit a structured facts block. OFF for the summary path: grantee-facing
    surfaces keep exactly their pre-feature shape.

    temporal_shift='past' (the planner's before/prior/used-to signal) widens the
    read to superseded revisions — the bi-temporal store keeps closed facts and
    a past-tense question is exactly what they answer. Superseded facts are
    rendered with an explicit no-longer-current marker so they can never read
    as present-tense truth.

    as_of (the planner's "in <Month>" point-in-time anchor, B1.1/T4) switches
    both reads to point-in-time: only facts whose validity covers as_of answer,
    and they answer WITHOUT the stale marker — they were current at the asked
    instant, marking them stale would misdescribe the point-in-time truth."""
    try:
        from ..features.facts.store import FactStore
    except Exception as exc:
        _note_lane_fault("facts_store", exc)
        return []
    store = FactStore(conn)
    include_closed = temporal_shift == "past" or bool(as_of)
    facts: List[Dict[str, Any]] = []
    subject_linked: set = set()
    seen_ids: set = set()
    # Plural folding ("hobbies"→"hobby") so terse fact predicates meet plural
    # query nouns; used for both the search and the overlap grade below.
    search_tokens = _plural_token_variants(_query_tokens(query_text))
    try:
        # Subject-first ONLY for entities the query actually names. The old
        # behavior also dumped every self-entity fact into every query — the
        # "owner lives in San Francisco" padding on all results.
        for entity in linked_entities:
            for fact in store.facts_for_subject(
                entity["entity_id"], as_of=as_of, include_closed=include_closed
            ):
                if fact["object_id"] not in seen_ids:
                    facts.append(fact)
                    seen_ids.add(fact["object_id"])
                    subject_linked.add(fact["object_id"])
        for fact in store.search(search_tokens, include_closed=include_closed):
            if as_of and not _fact_valid_at(fact, as_of):
                continue  # point-in-time read: only facts valid AT as_of answer
            if fact["object_id"] not in seen_ids:
                facts.append(fact)
                seen_ids.add(fact["object_id"])
    except Exception as exc:
        _note_lane_fault("facts_store", exc)
        logger.debug("fact store load skipped: %s", exc)
        return []

    tokens = set(search_tokens)
    items: List[Dict[str, Any]] = []
    for fact in facts:
        payload = fact.get("payload") or {}
        # `sensitivity` is read here whatever the caller asked for in the item
        # shape: it decides release (G6), so it cannot ride on the
        # `include_packet_fields` flag that decides PRESENTATION. Before this,
        # the summary lane built the gate item without it and the class was
        # invisible on exactly the path a grantee uses.
        gate_item = {
            "object_type": "fact",
            "disclosure": payload.get("disclosure"),
            "sensitivity": payload.get("sensitivity"),
        }
        if not _fact_release_allowed(gate_item, disclosure_tier, manifest):
            continue
        text = FactStore.render(fact)
        valid_to = fact.get("valid_to")
        if valid_to and not as_of:
            text += f" (no longer current — superseded {str(valid_to)[:10]})"
        # Overlap graded on the fact's own content — the rendered "owner …"
        # subject prefix guaranteed fake overlap on owner-phrased queries.
        content_blob = " ".join(
            [
                str(payload.get("predicate") or "").replace("_", " "),
                str(payload.get("object_value") or ""),
            ]
        ).lower()
        overlap = sum(1 for t in tokens if t in content_blob)
        if overlap == 0 and fact["object_id"] not in subject_linked and tokens:
            continue
        item = {
            "topic": text[:120],
            "summary_text": text,
            "record_id": fact["object_id"],
            "predicate": payload.get("predicate"),
            "retrieval_source": "fact",
            "relevance_score": round(min(1.0, 0.6 + 0.1 * overlap), 4),
            "_overlap": overlap,
        }
        if activity_time_range and disclosure_tier == "owner_raw":
            item["event_at"] = _fact_source_event_at(conn, fact)
        if include_packet_fields:
            item.update({
                "value": payload.get("object_value"),
                "valid_from": fact.get("valid_from"),
                "valid_to": fact.get("valid_to"),
                "altitude": payload.get("altitude") or fact.get("altitude"),
                "pack": payload.get("pack") or fact.get("ontology_id"),
                "sensitivity": payload.get("sensitivity"),
                "confidence": payload.get("confidence"),
            })
        items.append(item)
    items.sort(key=lambda i: i.pop("_overlap"), reverse=True)
    if activity_time_range:
        items = _activity_in_window(items, activity_time_range)
    return items[:10]


_ISO_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def _stat_artifact_date(fact: Dict[str, Any], created_at: Any) -> str:
    """The artifact's OWN date (ISO YYYY-MM-DD): payload period_end, then
    period_start, then the row's created_at. Staleness honesty (B1.5/T8): a
    served stat must carry when its numbers are from, not just the value."""
    for candidate in (fact.get("period_end"), fact.get("period_start"), created_at):
        date_iso = str(candidate or "")[:10]
        if _ISO_DATE_PREFIX_RE.match(date_iso):
            return date_iso
    return ""


def _load_stat_insight_items(
    conn,
    query_text: str,
    *,
    dimensions: Optional[List[str]] = None,
    disclosure_tier: str = "owner_raw",
    manifest: Optional[ScopeResolutionManifest] = None,
    limit: int = 8,
    first_person: bool = False,
    exposure_visible: bool = True,
) -> List[Dict[str, Any]]:
    """Aggregate-intent queries answer best from stat insights, not chunks."""
    import json as _json

    if conn is None:
        return []
    try:
        # No recency window: stats are keyed artifacts, not a stream — a
        # LIMIT-by-created_at made older stat families permanently unreachable
        # (calendar.commitment sat at rank 558/558). The safety cap is generous.
        rows = conn.execute(
            "SELECT payload_json, created_at FROM signal_facts WHERE fact_id LIKE 'stat:%' ORDER BY created_at DESC LIMIT 5000"
        ).fetchall()
    except Exception as exc:
        _note_lane_fault("stat_insights", exc)
        return []
    tokens = set(_query_tokens(query_text))
    wanted_dims = {d.lower() for d in (dimensions or [])}
    candidates: List[Tuple[Dict[str, Any], Any]] = []
    for payload_json, created_at in rows:
        try:
            fact = _json.loads(payload_json)
        except _json.JSONDecodeError:
            continue
        if manifest is not None and not _fact_disclosure_allowed(fact, disclosure_tier, manifest):
            continue
        text = str(fact.get("tag") or fact.get("summary_text") or "").strip()
        if not text:
            continue
        blob = f"{text} {fact.get('group_key') or ''} {fact.get('record_id') or ''}".lower()
        # Prefix matching bridges morphology ("committed"→"commitment",
        # "journaling"→"journal") — stat tags are terse, exact-token overlap
        # missed them.
        overlap = sum(1 for t in tokens if (t[:5] if len(t) >= 5 else t) in blob)
        # Token evidence is required; the dimension bonus only reorders. A
        # dimension match alone must not qualify stats for a query about a
        # topic that does not exist.
        if overlap <= 0:
            continue
        candidates.append((fact, created_at))
    if not exposure_visible:
        # P1.5: exposure profile off — the exposure ledger
        # ("activity.visits.by_title") is suppressed for every stat query, not
        # just first-person ones.
        kept = _suppress_exposure_ledger_entries([fact for fact, _ in candidates])
        kept_ids = {id(fact) for fact in kept}
        candidates = [(fact, ca) for fact, ca in candidates if id(fact) in kept_ids]
    if first_person:
        # Contract 5: a first-person ask reads the authored ledger — the
        # exposure ledger and a '.sent'-shadowed volume twin must not answer
        # "how many messages have I sent" with total thread volume (IMB6).
        kept = _apply_first_person_stat_preference([fact for fact, _ in candidates])
        kept_ids = {id(fact) for fact in kept}
        candidates = [(fact, ca) for fact, ca in candidates if id(fact) in kept_ids]

    scored: List[Tuple[Tuple[float, float], Dict[str, Any]]] = []
    for fact, created_at in candidates:
        text = str(fact.get("tag") or fact.get("summary_text") or "").strip()
        blob = f"{text} {fact.get('group_key') or ''} {fact.get('record_id') or ''}".lower()
        overlap = sum(1 for t in tokens if (t[:5] if len(t) >= 5 else t) in blob)
        dim_bonus = 1.0 if str(fact.get("dimension") or "").lower() in wanted_dims else 0.0
        score = overlap + dim_bonus
        if first_person and ".sent" in str(fact.get("record_id") or ""):
            score += 0.5  # authored-ledger preference (contract 5)
        # Tie-break equal lexical scores by the stat's own sample size: for
        # per-group count families ("Most visited: …") hundreds of groups
        # match the same query words, and the high-n groups ARE the answer.
        try:
            n_weight = float((fact.get("stat_summary") or {}).get("n") or 0.0)
        except (TypeError, ValueError):
            n_weight = 0.0
        # Staleness honesty (B1.5/T8): render the artifact's own date next to
        # the value. Substring needles over tags stay intact (suffix-only).
        date_iso = _stat_artifact_date(fact, created_at)
        summary_text = f"{text} (as of {date_iso})" if date_iso else text
        scored.append(
            (
                (score, n_weight),
                {
                    "topic": text[:120],
                    "summary_text": summary_text,
                    "record_id": fact.get("fact_id"),
                    "dimension": fact.get("dimension"),
                    "retrieval_source": "stat_insight",
                    "relevance_score": round(min(1.0, 0.5 + 0.15 * score), 4),
                },
            )
        )
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in scored[:limit]]


_RECENT_WINDOW_DAYS = 14
_RECENT_ITEM_LIMIT = 10


def _default_conn():
    try:
        from ..core.state import get_db_connection

        return get_db_connection()
    except Exception:
        return None


#: An index row's `record_type` (written by `embeddings_job._record_type`) -> the canonical table it stands for.
_RECORD_TYPE_TABLE: Dict[str, str] = {
    "ai_chat_message": "ai_chat_messages",
    "activity_event": "activity_events",
    "journal_entry": "journal_entries",
    "conversation_message": "conversation_messages",
    "profile_record": "profile_records",
    "calendar_event": "calendar_events",
    "transcript_segment": "transcript_segments",
}


def _index_row_unflagged(
    table: str,
    record_id: str,
    *,
    conn: Optional[Any],
    canonical: Optional[Any],
) -> bool:
    """True only when the row exists, carries the NSFW column, and `is_record_nsfw` passes it."""
    from ..disclosure.content_policy import is_record_nsfw

    row = _index_row(table, record_id, conn=conn, canonical=canonical)
    return bool(row) and "content_nsfw" in row and not is_record_nsfw(row)


def _index_row(table: str, record_id: str, *, conn: Optional[Any], canonical: Optional[Any]) -> Optional[Dict[str, Any]]:
    """The canonical row an index hit stands for, or None when it cannot be read."""
    from ..storage.adapters.sqlite.stores import _NATIVE_ID_COL

    if not record_id:
        return None
    try:
        if canonical is not None:
            row = canonical.get(table, record_id)
            return dict(row) if row else None
        if conn is not None:
            cursor = conn.execute(
                f"SELECT * FROM {table} WHERE {_NATIVE_ID_COL[table]}=? LIMIT 1", (record_id,)
            )
            found = cursor.fetchone()
            return dict(zip([d[0] for d in cursor.description], found)) if found else None
    except Exception as exc:  # noqa: BLE001 -- a row that cannot be read is not a pass
        logger.debug("index hit row read failed for %s: %s", table, exc)
    return None


def _index_current_texts(row: Dict[str, Any]) -> List[str]:
    """The texts the embeddings job hashes for this row as it is NOW: `embeddable_content` of the row itself, and
    of the row as `prepare_signal_record` hands it to the job. The two differ only for a row with no `content`
    (a browser visit, a calendar event with a description or category, a profile record with an organization, a
    location): the prepared copy carries the one-line summary (title alone, "[category] title", "@ place") where
    the bare row joins its descriptive fields with " — ". Every ingest path prepares; the activity reload path
    does not, so a stored hash may be either. Both are renderings of the current fields and nothing else, so a
    match to either proves the stored text is current. A rendering that cannot be built is left out."""
    from ..enrichment.jobs.canonical.brief_fallback import prepare_signal_record
    from ..features.signal.embed_context import embeddable_content

    texts: List[str] = []
    for render in (dict, prepare_signal_record):
        try:
            text = embeddable_content(render(dict(row)))
        except Exception:  # noqa: BLE001 -- a rendering that cannot be built proves nothing
            continue
        if text and text not in texts:
            texts.append(text)
    return texts


def _index_text_current(row: Optional[Dict[str, Any]], content_hash: Any) -> bool:
    """True only when the index hit's stored text was embedded from the row's current text: its `content_hash`
    (the embeddings job's sha256 of `embeddable_content`) equals the hash of one of the row's current renderings
    (`_index_current_texts`). A row rewritten since it was embedded (an edit, a re-capture, a re-import, a merged
    reply) keeps its old chunk and stored text until something re-embeds it; below the owner's tier that text must
    not be served (lane 194). No hash, no row, no text: no pass."""
    import hashlib

    if not row or not isinstance(content_hash, str) or not content_hash:
        return False
    return any(hashlib.sha256(text.encode("utf-8")).hexdigest() == content_hash for text in _index_current_texts(row))


def _index_hits_inside_grant(
    hits: List[Dict[str, Any]],
    *,
    conn: Optional[Any],
    manifest: ScopeResolutionManifest,
    disclosure_tier: str,
    canonical: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """Below the owner's tier, an index row stands only for a row the grant could read itself.

    The vector and recent lanes read `signal_embeddings`, chosen by source rather than by
    table, and hand its stored text to the summary. So a grantee read the indexed copy of
    a row from a table the grant never names (every table, under a scope with no sources;
    a journal source's entries under `places:read`, the location rows' source), and of a
    row the owner's NSFW decision withholds from every share. The canonical lane keeps both
    rules: only `manifest.canonical_tables`, and no flagged row. A hit whose table cannot be
    named (no `record_type`), or whose row or flag cannot be read, cannot be shown to be
    inside the grant and is dropped. The owner's tier is unchanged. `canonical` (the
    bundle's store) answers the flag when given; otherwise `conn` does.

    Lane 194: the stored text must also still be the row's text. A hit whose `content_hash` does
    not match the row's current text (or that carries none) is dropped, so a grantee never reads
    the pre-edit copy of a line rewritten after it was embedded.
    """
    if str(disclosure_tier or "") == "owner_raw" or not hits:
        return list(hits)
    from ..disclosure.content_policy import is_record_nsfw
    from ..storage.adapters.sqlite.stores import _NSFW_TAGGED_TABLES

    tables = set(manifest.canonical_tables or [])
    rows: Dict[Tuple[str, str], Optional[Dict[str, Any]]] = {}
    kept: List[Dict[str, Any]] = []
    for hit in hits:
        table = _RECORD_TYPE_TABLE.get(str(hit.get("record_type") or ""))
        if not table or table not in tables:
            continue
        key = (table, str(hit.get("record_id") or ""))
        if key not in rows:
            rows[key] = _index_row(table, key[1], conn=conn, canonical=canonical)
        row = rows[key]
        if table in _NSFW_TAGGED_TABLES and not (row and "content_nsfw" in row and not is_record_nsfw(row)):
            continue
        if not _index_text_current(row, hit.get("content_hash")):
            continue
        kept.append(_without_content_hash(hit))
    return kept


def _without_content_hash(hit: Dict[str, Any]) -> Dict[str, Any]:
    """The hit without the stored text's hash: it decides above and goes no further. A sha256 of a short line would
    let whoever receives it confirm a guessed text, and no reader downstream needs it (lane 194)."""
    if "content_hash" not in hit:
        return hit
    return {key: value for key, value in hit.items() if key != "content_hash"}


def _load_recent_summary_items(
    conn,
    *,
    source_ids: Optional[List[str]] = None,
    days: int = _RECENT_WINDOW_DAYS,
    limit: int = _RECENT_ITEM_LIMIT,
    disclosure_tier: str = "owner_raw",
    manifest: Optional[ScopeResolutionManifest] = None,
    time_range: Optional[Tuple[str, str]] = None,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Freshest records as an ordered fusion contributor.

    Guarantees the last two weeks are always *representable* in the summary
    regardless of semantic similarity — recency is a first-class relevance
    signal, not a tiebreaker. Below the owner's tier only rows inside the grant
    count (`_index_hits_inside_grant`); with no manifest, none can be shown to.
    """
    if conn is None:
        return []
    grantee = str(disclosure_tier or "") != "owner_raw"
    if grantee and manifest is None:
        return []
    # The row's table, read only below the owner's tier: an index without the column then fails
    # the query, and the lane fault below returns nothing, rather than serving unchecked rows.
    index_columns = {row[1] for row in conn.execute("PRAGMA table_info(signal_embeddings)")}
    has_type = "record_type" in index_columns
    # Grantees must have a typed index to prove the canonical row is in their grant, and the
    # chunk's content_hash to prove its stored text is still the row's (lane 194).
    has_hash = "content_hash" in index_columns
    if grantee and not (has_type and has_hash):
        return []
    type_sql = (", record_type" if has_type else "") + (", content_hash" if has_hash else "")
    event_clock = "e.event_at"
    if has_type:
        clauses = []
        for kind, (table, key, clock) in _index_clock_specs(conn).items():
            clauses.append(f"WHEN e.record_type = '{kind}' THEN (SELECT {clock} FROM {table} WHERE {key} = e.record_id)")
        if clauses:
            event_clock = "CASE " + " ".join(clauses) + " ELSE e.event_at END"
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=max(1, days))).isoformat()
    date_sql = "julianday(event_at) BETWEEN julianday(?) AND julianday(?)"
    params: List[Any] = [cutoff, (now or datetime.now(timezone.utc)).isoformat()]
    if time_range:
        params = list(time_range)
    # A message's index clock is copied from its own `event_at`, or from a later connector clock,
    # when it is embedded, so one whose index clock is older than the window cannot have its
    # canonical clock inside it (and main, which filtered on the index clock, never showed it).
    # Leave those out before the per-row source lookup above runs: at 100k index rows that lookup
    # on every row cost about 10x the whole lane. An index clock `julianday` cannot read is kept
    # for the lookup. A journal entry may be dated ahead of its writing (`starts_at`), so its rows
    # always get the lookup, as they did before messages had one.
    prefilter_sql = ""
    if has_type:
        prefilter_sql = (" AND (e.record_type = 'journal_entry' OR julianday(e.event_at) IS NULL"
                         " OR julianday(e.event_at) >= julianday(?))")
        params.insert(0, params[0])
    source_sql = ""
    ids = [str(s) for s in (source_ids or []) if str(s).strip()]
    if ids:
        source_sql = f" AND source_id IN ({','.join('?' for _ in ids)})"
        params.extend(ids)
    params.append(max(1, limit))
    order_sql = "julianday(event_at) DESC"
    if time_range:
        order_sql = "ROW_NUMBER() OVER (PARTITION BY date(event_at) ORDER BY julianday(event_at) DESC), julianday(event_at) DESC"
    try:
        rows = conn.execute(
            f"""
            WITH candidates AS MATERIALIZED (
                SELECT e.record_id, e.source_id, e.signal_dimension, e.text_preview,
                       e.event_at, e.chunk_index{', e.record_type' if has_type else ''}{', e.content_hash' if has_hash else ''}
                FROM signal_embeddings e
                WHERE e.chunk_index = 0{prefilter_sql}
            ),
            dated_index AS (
                SELECT e.record_id, e.source_id, e.signal_dimension, e.text_preview,
                       {event_clock} AS event_at, e.chunk_index{', e.record_type' if has_type else ''}{', e.content_hash' if has_hash else ''}
                FROM candidates e
            )
            SELECT record_id, source_id, signal_dimension, text_preview, event_at{type_sql}
            FROM dated_index
            WHERE chunk_index = 0 AND event_at IS NOT NULL AND {date_sql}{source_sql}
            ORDER BY {order_sql}
            LIMIT ?
            """,
            params,
        ).fetchall()
    except Exception as exc:
        _note_lane_fault("recent", exc)
        logger.debug("recent summary items skipped: %s", exc)
        return []
    if grantee:
        kept = _index_hits_inside_grant(
            [{"record_id": row[0], "record_type": row[5], "content_hash": row[6], "_row": row} for row in rows],
            conn=conn,
            manifest=manifest,
            disclosure_tier=disclosure_tier,
        )
        rows = [hit["_row"] for hit in kept]
    items: List[Dict[str, Any]] = []
    for row in rows:
        record_id, source_id, dimension, preview, event_at = row[:5]
        text = str(preview or "").strip()
        if not text:
            continue
        items.append(
            {
                "topic": text[:120],
                "summary_text": text,
                "record_id": record_id,
                "source_id": source_id,
                "signal_dimension": dimension,
                "event_at": event_at,
                "retrieval_source": "recent",
                **({"record_type": row[5]} if has_type else {}),
            }
        )
    return _hydrate_owner_index_previews(items, conn, disclosure_tier=disclosure_tier)


def _annotate_owner_chat_urls(items, conn, *, now=None):
    """Attach an observed original URL to eligible owner ChatGPT evidence only.

    Prefer the message's captured thread identity (branches can share messages).
    Never construct a URL or interpret URLs mentioned inside message content.
    """
    from urllib.parse import urlsplit, urlunsplit
    from ..principal import current_principal
    if conn is None or str(getattr(current_principal(), "cls", "")) not in {"owner_app", "owner_automation", "owner_agent"}:
        return items
    ids = list({str(i.get("record_id") or "") for i in items if i.get("record_id")})
    threads = {}
    try:
        for offset in range(0, len(ids), 400):
            batch = ids[offset:offset + 400]
            rows = conn.execute(
                "SELECT message_id, conversation_id, metadata_json FROM ai_chat_messages "
                "WHERE source_id IN ('chatgpt_ui_conversation','chatgpt_file_ingestion') AND "
                f"message_id IN ({','.join('?' for _ in batch)})", batch).fetchall()
            for rid, cid, metadata in rows:
                try:
                    meta = json.loads(metadata or "{}")
                except (ValueError, TypeError):
                    meta = {}
                tid = meta.get("thread_id") if isinstance(meta, dict) else None
                tid = tid or (str(cid)[8:] if str(cid).startswith("chatgpt:") else "")
                if re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", str(tid)):
                    threads[str(rid)] = str(tid)
        urls = {}
        tids = sorted(set(threads.values()))
        for offset in range(0, len(tids), 100):
            batch = tids[offset:offset + 100]
            rows = conn.execute(
                "SELECT url FROM browser_visits WHERE (" + " OR ".join("url LIKE ?" for _ in batch) + ") "
                "AND julianday(visited_at) <= julianday(?) ORDER BY julianday(visited_at) DESC",
                [f"%/c/{tid}%" for tid in batch] + [(now or datetime.now(timezone.utc)).isoformat()]).fetchall()
            for (url,) in rows:
                try:
                    parsed = urlsplit(url)
                    tid = parsed.path.rstrip("/").split("/")[-1]
                    if (parsed.scheme != "https" or parsed.hostname not in {"chatgpt.com", "chat.openai.com"}
                            or parsed.username or parsed.password or parsed.port not in (None, 443)
                            or not parsed.path.rstrip("/").endswith("/c/" + tid) or tid not in batch):
                        continue
                    # Query strings/fragments are unnecessary to identify the conversation.
                    urls.setdefault(tid, urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", "")))
                except (ValueError, TypeError):
                    continue
        for item in items:
            url = urls.get(threads.get(str(item.get("record_id") or "")))
            if url:
                item["source_url"] = url
                item["source_url_basis"] = "observed_browser_url_exact_thread"
    except Exception:
        # Old databases without URL storage still return their normal evidence.
        pass
    return items


def _annotate_owner_conversation_origins(items, conn):
    """Attach navigation IDs only for evidence already returned to its owner."""
    from ..principal import current_principal
    if conn is None or str(getattr(current_principal(), "cls", "")) not in {"owner_app", "owner_automation"}:
        return items
    ids = list({str(item.get("record_id") or "") for item in items if item.get("record_id")})
    for table, key, thread in (("ai_chat_messages", "message_id", "conversation_id"),
                               ("conversation_messages", "message_id", "conversation_id"),
                               ("transcript_segments", "segment_id", "transcript_id")):
        context = {}
        try:
            for offset in range(0, len(ids), 400):
                batch = ids[offset:offset + 400]
                rows = conn.execute(
                    f"SELECT {key}, {thread}, source_id FROM {table} WHERE {key} IN ({','.join('?' for _ in batch)})", batch).fetchall()
                context.update({str(row[0]): row for row in rows})
        except Exception:
            # Older databases may not have every conversation family yet.
            continue
        for item in items:
            row = context.get(str(item.get("record_id") or ""))
            if row and not item.get("origin_table"):
                item.update({"origin_table": table, key: str(row[0]), thread: str(row[1])})
                if row[2]:
                    item["source_id"] = str(row[2])
    return items


def _annotate_owner_ai_threads(items: List[Dict[str, Any]], conn, *, now=None) -> List[Dict[str, Any]]:
    """Give an owner's chat snippets their conversation context, from existing records.

    The join annotates only already eligible message IDs; it never retrieves
    additional message bodies or participates in a grantee's disclosure.
    """
    from ..principal import current_principal
    if conn is None or str(getattr(current_principal(), "cls", "")) not in {"owner_app", "owner_automation", "owner_agent"}:
        return items
    items = _annotate_owner_conversation_origins(items, conn)
    ids = list({str(i.get("record_id") or "") for i in items if i.get("record_id")})
    context = {}
    headings = {}
    heading_levels = {}
    try:
        for offset in range(0, len(ids), 400):
            batch = ids[offset:offset + 400]
            rows = conn.execute(
                "SELECT m.message_id, m.conversation_id, c.title FROM ai_chat_messages m "
                "LEFT JOIN ai_chat_conversations c ON c.conversation_id = m.conversation_id "
                f"WHERE m.message_id IN ({','.join('?' for _ in batch)})", batch).fetchall()
            context.update({str(r[0]): (str(r[1]), str(r[2] or "")) for r in rows})
        # Some UI captures omit the conversation title. An explicit, unnumbered
        # document heading is useful source context; keep its provenance and do
        # not manufacture a project name from an untitled snippet.
        missing = list({cid for cid, title in context.values() if not title})
        for offset in range(0, len(missing), 400):
            batch = missing[offset:offset + 400]
            reference = (now or datetime.now(timezone.utc)).isoformat()
            rows = conn.execute(
                "SELECT conversation_id, message_id, event_at, substr(content,1,200) "
                "FROM ai_chat_messages WHERE "
                f"conversation_id IN ({','.join('?' for _ in batch)}) "
                "AND (content LIKE '# %' OR content LIKE '## %') "
                "AND julianday(event_at) <= julianday(?) ORDER BY julianday(event_at) DESC", batch + [reference]).fetchall()
            for cid, rid, event_at, prefix in rows:
                heading = re.match(r"^#{1,2}\s+([^\n]{8,160})(?:\n|$)", str(prefix or ""))
                if heading and not re.match(r"\d|(?:section|part)\s+\d", heading[1], re.I):
                    level = len(str(prefix).split(" ", 1)[0])
                    if str(cid) not in headings or level < heading_levels[str(cid)]:
                        headings[str(cid)] = (heading[1].strip(), str(rid), str(event_at))
                        heading_levels[str(cid)] = level
    except Exception:
        return items
    for item in items:
        value = context.get(str(item.get("record_id") or ""))
        if value:
            item["conversation_id"] = value[0]
            if value[1]:
                item["conversation_title"] = value[1]
                item["conversation_title_source"] = "conversation_record"
            elif value[0] in headings:
                heading, rid, event_at = headings[value[0]]
                item["conversation_title"] = heading
                item["conversation_title_source"] = "message_heading"
                item["conversation_title_record_id"] = rid
                item["conversation_title_event_at"] = event_at
    return _annotate_owner_chat_urls(items, conn, now=now)


def _fusion_item_key(item: Dict[str, Any]) -> str:
    record_id = str(item.get("record_id") or "")
    retrieval = str(item.get("retrieval_source") or "")
    # contact_identifiers alias contact_id as record_id (same as the contacts
    # row). Collapsing them under one fusion key lets a token-heavier email/phone
    # summary replace the display-name row — C15 "contact John" then misses
    # "Echo Foxtrot". Keep identifier rows distinct from the contact + each other.
    if record_id and retrieval.startswith("canonical:contact_identifiers"):
        ident = str(item.get("summary_text") or item.get("topic") or "")[:80]
        return f"rec:{record_id}|ident:{ident}"
    # user_goals.record_id is the source ai_chat / message id. Collapsing the
    # extracted goal with the full chat row under rec:{id} lets the shorter
    # goal_text win (goals lane is fused first) and drops needle fragments that
    # only live in the message — C26 "goals extraction personal" then misses
    # "coverage, and pursue edtech". Keep each goal distinct from the message
    # and from sibling goals on the same source record.
    if record_id and retrieval == "user_goal":
        goal_id = str(item.get("goal_id") or item.get("summary_text") or "")[:80]
        return f"rec:{record_id}|goal:{goal_id}"
    # entity_mention rows are POINTERS, not content: `entity_context_items` emits
    # "<surface> in <table>" for a record it never reads. Collapsing them under
    # rec:{id} lets the pointer win the payload — `best_item` keeps the FIRST lane
    # to claim a key and `entities` fuses ahead of `canonical` — so whenever a
    # mention happens to point at a record, the owner's actual sentence is replaced
    # by "2026-03-13 — Anthropic". That was already true of the canonical lane
    # before the entity-thread lane existed; both are shadowed identically. Third
    # instance of the two cases above, and the same remedy.
    if record_id and retrieval == "entity_mention":
        return f"rec:{record_id}|mention:{str(item.get('entity_id') or '')}"
    if record_id:
        return f"rec:{record_id}"
    cluster_id = str(item.get("cluster_id") or "")
    if cluster_id:
        return f"cluster:{cluster_id}"
    return f"txt:{retrieval}:{str(item.get('topic') or '')[:80]}"


# Contributors whose items describe *current state* rather than events in
# time: facts carry their own validity intervals, stats fold their own
# windows, briefs and dossiers are maintained snapshots. Decaying these by
# created_at would punish exactly the artifacts built to stay current.
_NO_DECAY_FUSION_SOURCES = frozenset(
    # `derived_objects` belongs here for the same reason `facts_store` does:
    # a RelationshipEdge or a dossier is a statement about how things ARE, not
    # an event that happened at a time. Decaying it would rank the owner's
    # mother below last night's chatter.
    # S6 "graph": an edge is a statement about how things stand between two
    # entities, not an event — decayed by created_at, the owner's closest
    # collaborator would rank below last night's chatter.
    {"stat_insights", "facts_store", "entities", "briefs", "goals", "derived_objects", "graph"}
)

# Contributors whose items are derived from records rather than being records: stats,
# facts, entity dossiers and edges, derived objects, graph edges, extracted goals and
# emotions, briefs, clusters, dimension facts. With TOPOS_EVIDENCE_SHAPING on, their
# share of the fused list is bounded while record lanes still have evidence (rule 4 in
# `evidence_shaping`). The split is by kind of evidence, never by connector. One item
# kind of the `entities` lane is not derived: an `entity_mention` names one source
# record by id, so it counts as a reference to that record (`_record_reference_item`).
_DERIVED_FUSION_SOURCES = frozenset(
    {
        "stat_insights", "facts_store", "entities", "derived_objects", "graph",
        "goals", "emotions", "briefs", "clusters", "signal_facts",
    }
)


def _recency_decay_factor(
    item: Dict[str, Any],
    *,
    now: datetime,
    half_life_days: float,
    floor: float,
) -> float:
    ts = _parse_row_timestamp(item)
    if ts is None:
        return 1.0
    age_days = max(0.0, (now - ts).total_seconds() / 86400.0)
    return max(floor, 0.5 ** (age_days / half_life_days))


def _rrf_fuse_summary_lists(
    lists: List[Tuple[str, float, List[Dict[str, Any]]]],
    *,
    k: int = 60,
    cap: int = _SUMMARY_ITEM_CAP,
    now: Optional[datetime] = None,
    context_sources: frozenset = frozenset(),
    rare_tokens: Optional[List[str]] = None,
    rare_token_groups: Optional[List[Dict[str, int]]] = None,
    content_token_groups: Optional[List[List[str]]] = None,
    min_per_source: Optional[Dict[str, int]] = None,
    source_head_guarantees: Optional[Dict[str, int]] = None,
    goal_cap: Optional[int] = None,
    ledger: Optional[Any] = None,
    activity_time_range: Optional[Tuple[str, str]] = None,
    vector_head: int = 0,
    derived_share: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Fuse ordered contributor lists with weighted reciprocal rank fusion.

    Each entry is (source_name, weight, ordered_items). Scores from different
    contributors are never compared directly — only ranks are, which is the
    whole point: cosine similarities, keyword overlaps, and fixed brief scores
    live on incomparable scales.

    Time-stamped event items (vector hits, canonical rows) additionally decay
    by 2^(-age/half_life) toward a floor, so "relevant" drifts with the
    present instead of treating a message from last year and last night as
    interchangeable. Current-state contributors are exempt (see
    _NO_DECAY_FUSION_SOURCES).

    Abstention: `context_sources` name contributors that only add color around
    real findings (briefs, recent window, dimension filler) — they can never
    justify a non-empty result by themselves. And when the query carried
    `rare_tokens` (a specific ask), at least one evidence item must actually
    contain one of them, or the honest answer is nothing.

    `rare_token_groups` runs that gate ONCE PER PART of a multi-part request and vetoes
    only when EVERY part is vetoed. The flat `rare_tokens` form is the one-part case and
    is evaluated identically — but a multi-part request handed the flat form is a gate
    that cannot work: one unevidenced token anywhere empties every part's lane, so a
    report's specific section takes down its ordinary sections and the sections most in
    need of the gate are exactly the ones it can never fire for.

    An absent word (df ≤ 2 and no candidate contains it) empties a part only when such
    words are not OUTNUMBERED by the words the candidates do evidence. "My Sunday bike
    rides" with `sunday` nowhere in the corpus and `bike`, `rides` in every candidate is
    an ask the store answers, narrowed by a day it never names; "zorblatt tourism" and a
    one-for-one tie ("competitive falconer", only `competitive` evidenced) are still
    vetoed. `content_token_groups` — the part's content tokens, same order as the
    groups — is the vocabulary that count runs over when given: on a large store the
    subject words are common, never in the rare map, and a count over the map alone sees
    only the absent word. Without it the map's own keys are counted.

    Three of those returns are empty and they are NOT the same empty: nothing was
    ever a candidate, or candidates existed and the rare gate vetoed them. Told
    apart they are "connect a source" and "you asked about something your data does
    not mention"; conflated they are both "no data", which is how a report came to
    tell the owner their journal "may not be synced" while it sat indexed. `ledger`
    (optional, never load-bearing) is where that distinction is written down.

    `derived_share` (None or 1.0 = off) holds items that only derived lanes contributed
    to that share of every prefix of the ranked selection while record evidence remains
    (`evidence_shaping.bounded_derived_selection`). Without it, weights of 1.5–2.0 on
    derived lanes that never decay put their first ~30 items above a record lane's best
    item, and on the owner's snapshot vector items filled 0.2% of the fused top 20.
    The dated-activity branch keeps its own day-coverage selection.
    """
    from ..features.signal.vector_settings import (
        fusion_recency_enabled,
        fusion_recency_floor,
        fusion_recency_half_life_days,
    )

    if activity_time_range:
        lists = [(name, weight, _activity_in_window(items, activity_time_range)) for name, weight, items in lists]
        context_sources = frozenset()  # dated recent records are evidence for activity recall

    evidence_items = [
        item for source_name, _, ordered in lists
        if source_name not in context_sources
        for item in ordered
    ]
    if not evidence_items:
        if ledger is not None:
            # An empty candidate/window says nothing about the underlying
            # store. Let the final canonical-store probe decide the cause.
            ledger.record(
                _N.STAGE_RETRIEVAL,
                "emptied",
                "no_evidence_lane_returned_rows",
            )
        return []
    groups: List[Dict[str, int]] = []
    if rare_token_groups is not None:
        groups = [dict(g) for g in rare_token_groups]
    elif rare_tokens:
        groups = [
            dict(rare_tokens) if isinstance(rare_tokens, dict)
            else {t: 1 for t in rare_tokens}
        ]
    if groups:
        blobs = [_item_text_blob(item) for item in evidence_items]

        def _evidenced(token: str) -> bool:
            # Variant-aware: items saying 'journal' evidence a 'journaling' ask.
            return any(v in blob for v in _token_variants(token) for blob in blobs)

        narrowed: List[Tuple[int, List[str]]] = []

        def _veto_for(
            part: int, rare_dfs: Dict[str, int], content: Optional[List[str]], *, note: bool = True
        ) -> Optional[Tuple[str, List[str]]]:
            """(reason_slug, offending_tokens) if THIS part's ask is unanswerable."""
            if not rare_dfs:
                # No needles in this part — it never carried a specific ask, so it has
                # nothing to be unanswerable about (a pure date-scoped "my week" is
                # narrowed by its window alone).
                return None
            # An effectively-absent token (df ≤ 2: zero, or a porter-stem collision
            # like 'falconer'→'falcon' df 1) that no returned item contains is a word
            # the owner asked about and the data does not hold. It empties the part
            # only when such words are not OUTNUMBERED by the words the items do
            # evidence. Measured 31 Oct 2026 on three LongMemEval stores (~500 AI-chat
            # turns each, real ingest path): one absent qualifier ('sunday',
            # 'homegrown') or a person's name the privacy filter had turned into
            # [NAME] in the index text dropped 43–57 candidates with every other
            # content word evidenced and the gold turn at vector rank 2–4, while raw
            # mode answered the same store. A lone fabricated subject still vetoes;
            # so does a tie. Answer-shape vocabulary ('cadence', 'frequency') is
            # excluded upstream by the token stoplist — it describes the aggregate
            # wanted, not row content.
            unevidenced = [t for t, df in rare_dfs.items() if df <= 2 and not _evidenced(t)]
            if unevidenced:
                vocabulary = list(rare_dfs) if content is None else [
                    t for t in dict.fromkeys(content)
                    if t not in _OUTPUT_SHAPE_TOKENS and not _is_bare_integer(t)
                ]
                evidenced = [t for t in vocabulary if _evidenced(t)]
                if len(unevidenced) >= len(evidenced):
                    return "rare_token_unevidenced", unevidenced
                if note:
                    narrowed.append((part, unevidenced))
            # A query with SEVERAL rare tokens is a specific ask even when stem
            # collisions keep each df nonzero ('years as a competitive falconer':
            # falconer→'falcon' df 1, competitive df 26): if NONE of them is
            # evidenced, nothing retrieved is about the ask. A single weakly-rare
            # token ('journaling' df 5, 'cadence' df 1) never vetoes alone — the
            # derived layers may answer it without containing the word.
            if len(rare_dfs) >= 2 and not any(_evidenced(t) for t in rare_dfs):
                return "no_rare_token_evidenced", sorted(rare_dfs)
            return None

        contents: List[Optional[List[str]]] = [None] * len(groups)
        if content_token_groups is not None:
            for i, tokens in enumerate(content_token_groups[: len(groups)]):
                contents[i] = [str(t) for t in tokens]
        vetoes = [_veto_for(i, group, contents[i]) for i, group in enumerate(groups)]
        if all(veto is not None for veto in vetoes):
            # Every part is unanswerable — the same honest empty as before. The
            # reported reason is the first part's, which for a one-part request is
            # byte-identical to the pre-multi-needle ledger entry.
            reason, tokens = vetoes[0]  # type: ignore[misc]
            if ledger is not None:
                ledger.empty(
                    _N.CAUSE_GATE_VETOED,
                    stage=_N.STAGE_RARE_GATE,
                    reason=reason,
                    dropped=len(evidence_items),
                    # Local only — the tokens are the owner's words.
                    detail={
                        "tokens": tokens,
                        "n_rare": len(groups[0]),
                        "parts_vetoed": len(groups),
                        "n_parts": len(groups),
                    },
                )
            return []
        if ledger is not None and any(veto is not None for veto in vetoes):
            # SOME part was unanswerable and the rest were not. Before per-part
            # needles this was an empty answer for all of them; now it is a narrowing
            # worth naming, so a section that genuinely has nothing can still say so.
            ledger.record(
                _N.STAGE_RARE_GATE,
                "scoped",
                "rare_gate_partial_veto",
                detail={
                    "parts_vetoed": [i for i, v in enumerate(vetoes) if v is not None],
                    "n_parts": len(groups),
                },
            )
        if ledger is not None and narrowed:
            # A part kept over an absent word: the answer is about the subject the
            # candidates evidence, not about the word the corpus lacks, and the ledger
            # says so. Local only — the words are the owner's.
            ledger.record(
                _N.STAGE_RARE_GATE,
                "scoped",
                _N.REASON_ABSENT_TOKEN_OUTNUMBERED,
                detail={
                    "tokens": sorted({t for _, tokens in narrowed for t in tokens}),
                    "parts_narrowed": [i for i, _ in narrowed],
                    "n_parts": len(groups),
                },
            )

    decay_on = fusion_recency_enabled()
    half_life = fusion_recency_half_life_days()
    floor = fusion_recency_floor()
    now = now or datetime.now(timezone.utc)

    scores: Dict[str, float] = {}
    best_item: Dict[str, Dict[str, Any]] = {}
    best_source: Dict[str, str] = {}
    contributors: Dict[str, List[str]] = {}
    query_tokens = set().union(*(set(group) for group in groups)) if groups else set()

    def support_count(item: Dict[str, Any]) -> int:
        blob = _item_text_blob(item)
        return sum(any(v in blob for v in _token_variants(token)) for token in query_tokens)

    for source_name, weight, ordered in lists:
        apply_decay = decay_on and source_name not in _NO_DECAY_FUSION_SOURCES
        for rank, item in enumerate(ordered):
            key = _fusion_item_key(item)
            decay = (
                _recency_decay_factor(item, now=now, half_life_days=half_life, floor=floor)
                if apply_decay
                else 1.0
            )
            scores[key] = scores.get(key, 0.0) + weight * decay / (k + rank + 1)
            contributors.setdefault(key, []).append(source_name)
            # Duplicate views must retain the payload that supports the ask.
            # A context-only pointer cannot replace substantive evidence sharing
            # its record ID, even when that pointer has a larger lane weight.
            replace_payload = key not in best_item
            if not replace_payload and source_name not in context_sources:
                replace_payload = (
                    best_source[key] in context_sources
                    or support_count(item) > support_count(best_item[key])
                )
            if replace_payload:
                best_item[key] = dict(item)
                best_source[key] = source_name
                if apply_decay and decay < 1.0:
                    best_item[key]["recency_factor"] = round(decay, 4)

    if not scores:
        return []
    max_score = max(scores.values()) or 1.0
    ranked = sorted(scores.items(), key=lambda pair: pair[1], reverse=True)

    bound_derived = derived_share is not None and derived_share < 1.0 and not activity_time_range

    def _record_reference_item(key: str) -> bool:
        # A pointer to one source record, not a summary computed from records. Measured on
        # the owner's snapshot: every routed browser and iMessage answer the bound lost
        # was one of these, demoted below derived items as if it were derived.
        return str(best_item[key].get("retrieval_source") or "") == "entity_mention"

    def _bounded_selection(keys: List[str], limit: int) -> List[str]:
        from .evidence_shaping import bounded_derived_selection

        return bounded_derived_selection(
            keys,
            is_derived=lambda key: not _record_reference_item(key) and all(
                c in _DERIVED_FUSION_SOURCES for c in contributors.get(key) or ()
            ),
            is_record=lambda key: _record_reference_item(key) or any(
                c not in _DERIVED_FUSION_SOURCES and c not in context_sources
                for c in contributors.get(key) or ()
            ),
            share=float(derived_share or 0.0),
            cap=limit,
        )
    if activity_time_range:
        ranked.sort(key=lambda pair: _parse_instant(best_item[pair[0]].get("event_at") or best_item[pair[0]].get("occurred_at") or best_item[pair[0]].get("ts")), reverse=True)
        min_per_source = None
    if activity_time_range:
        # Share the fixed budget across days, then distinct conversations within
        # each day. One token record per earlier day cannot represent its work.
        day_keys: Dict[Any, List[str]] = {}
        for key, _ in ranked:
            ts = _parse_instant(best_item[key].get("event_at") or best_item[key].get("occurred_at") or best_item[key].get("ts"))
            day = ts.astimezone((now or datetime.now(timezone.utc)).tzinfo).date()
            day_keys.setdefault(day, []).append(key)
        def is_goal(key):
            return str(best_item[key].get("retrieval_source") or "").lower() in {"user_goal", "derived:goal", "derived:user_goals"}
        for day, keys in day_keys.items():
            heads, tails, threads = [], [], set()
            # Prefer an actual source to its extracted goals at equal time.
            for key in sorted(keys, key=is_goal):
                thread = str(best_item[key].get("conversation_id") or key)
                if thread in threads:
                    tails.append(key)
                else:
                    threads.add(thread)
                    heads.append(key)
            day_keys[day] = heads + tails
        chosen = set()
        goal_count = 0
        goal_limit = max(0, goal_cap) if goal_cap is not None else cap
        while len(chosen) < cap and any(day_keys.values()):
            for keys in day_keys.values():
                while keys:
                    key = keys.pop(0)
                    if is_goal(key) and goal_count >= goal_limit:
                        continue
                    chosen.add(key)
                    goal_count += int(is_goal(key))
                    break
                if len(chosen) >= cap:
                    break
        selected = [key for key, _ in ranked if key in chosen]
    else:
        selection_ranked = ranked
        if goal_cap is not None:
            def is_goal(key: str) -> bool:
                return str(best_item[key].get("retrieval_source") or "").lower() in {
                    "user_goal", "derived:goal", "derived:user_goals",
                }
            # One budget for every representation of a goal. Prefer direct
            # goal-store payloads, then indexed goals. Keep the complete ranking
            # for the support gate below: a specific matching goal may still be
            # needed even when the ordinary goal/context budget is exhausted.
            goal_keys = [key for key, _ in ranked if is_goal(key)]
            goal_keys.sort(key=lambda key: best_item[key].get("retrieval_source") != "user_goal")
            allowed_goals = set(goal_keys[:max(0, goal_cap)])
            selection_ranked = [(key, score) for key, score in ranked if not is_goal(key) or key in allowed_goals]
        if bound_derived:
            selected = _bounded_selection([key for key, _ in selection_ranked], cap)
        else:
            selected = [key for key, _ in selection_ranked[:cap]]
    if ledger is not None and len(ranked) > cap:
        ledger.record(
            _N.STAGE_RETRIEVAL,
            "capped",
            "summary_item_cap",
            dropped=len(ranked) - cap,
        )

    # Per-lane diversity floor: weighted RRF buries a lane whose evidence is
    # genuinely relevant but appears in ONLY that lane (authored goals for "what
    # have I been working on") under high-volume overlapping lanes (vector +
    # recent). For the named lanes, guarantee a minimum representation by
    # promoting their top-scored items over the lowest-scored non-pinned items.
    # Gated by the caller (only goal-intent queries pin "goals"), so ordinary
    # queries fuse exactly as before.
    if min_per_source:
        pinned = set(min_per_source)
        selected_set = set(selected)
        for lane, minimum in min_per_source.items():
            have = sum(1 for key in selected if lane in contributors.get(key, []))
            if have >= minimum:
                continue
            candidates = [
                key for key, _ in ranked
                if lane in contributors.get(key, []) and key not in selected_set
            ]
            evictable = [
                key for key in reversed(selected)
                if not (set(contributors.get(key, [])) & pinned)
            ]
            for promote in candidates[: minimum - have]:
                if not evictable:
                    break
                drop = evictable.pop(0)
                selected_set.discard(drop)
                selected_set.add(promote)
        selected = [key for key, _ in ranked if key in selected_set][:cap]
        if bound_derived:
            # Same set; re-sorting by score alone would put every promoted record back
            # behind the derived items it was promoted past.
            selected = _bounded_selection(selected, cap)

    # Preserve the head of a primary source's own ranking. Cross-lane overlap
    # can boost lower-ranked rows above that head, so merely counting how many
    # canonical rows survived does not protect the source's best findings.
    # Context-only lanes cannot earn a guarantee. Specific asks already pin
    # their matching witnesses below; promoting unrelated source heads would
    # dilute those lookups. Temporal selection keeps its day-coverage contract.
    heads: List[str] = []
    if source_head_guarantees and not activity_time_range and not any(groups):
        for source_name, _, ordered in lists:
            if source_name in context_sources:
                continue
            quota = max(0, int(source_head_guarantees.get(source_name, 0)))
            lane_keys = list(dict.fromkeys(_fusion_item_key(item) for item in ordered))
            heads.extend(key for key in lane_keys[:quota] if key in best_item and key not in heads)
        selected = (heads + [key for key in selected if key not in heads])[:cap]

    # The vector lane's own best evidence hits, kept at the head. RRF scores a lane by
    # weight / (k + rank), and this lane fuses at 1.0 with recency decay while stat
    # insights (2.0) and facts, entities and derived objects (1.5) fuse undecayed: at
    # k=60 a stat insight at rank 60 outscores the vector lane's FIRST hit, so a dense
    # corpus filled every slot before it. That hit is the closest record to the question
    # whichever source holds it, and `semantic_hits` never reach an answer on their own
    # (the game layer rebuilds `public_result` from `summaries`). Unlike the source heads
    # above it holds for a specific ask too, behind that ask's witnesses below; only
    # `vector`, never its sub-floor `vector_context`; and an eviction it causes never
    # takes a `min_per_source` floor's item. Temporal selection keeps its day coverage.
    if vector_head and not activity_time_range:
        lane = next((ordered for name, _, ordered in lists if name == "vector"), [])
        lead = [
            key for key in dict.fromkeys(_fusion_item_key(item) for item in lane)
            if key in best_item and key not in heads
        ][:vector_head]
        if lead:
            rest = [key for key in selected if key not in heads and key not in lead]
            floors = set(min_per_source or ())
            while rest and len(heads) + len(lead) + len(rest) > cap:
                rest.remove(next(
                    (key for key in reversed(rest) if not set(contributors.get(key, [])) & floors),
                    rest[-1],
                ))
            selected = (heads + lead + rest)[:cap]

    if groups and not activity_time_range:
        # Keep witnesses for the same conditions that admitted the query above.
        # This is a query-support constraint across semantic types, not another
        # lane weight: enrichment may add context without evicting the evidence
        # that established answerability. Put witnesses first so a smaller client
        # budget keeps them too. RRF breaks ties and orders remaining context.
        eligible = [key for key, _ in ranked if best_source[key] not in context_sources]
        witness_tokens = list(dict.fromkeys(
            [*query_tokens, *(t for part in contents if part for t in part)]
        ))
        token_keys = {
            token: {key for key in eligible if any(v in _item_text_blob(best_item[key]) for v in _token_variants(token))}
            for token in witness_tokens
        }
        requirements: List[set] = []
        for i, (group, veto) in enumerate(zip(groups, vetoes)):
            if veto is not None:
                continue
            requirements.extend(token_keys[token] for token, df in group.items() if df <= 2)
            if any(i == part for part, _ in narrowed):
                # Kept over an absent word: the words that outnumbered it are what
                # admitted the part, so the release must carry their witnesses too.
                vocabulary = contents[i] if contents[i] is not None else list(group)
                requirements.extend(
                    token_keys[t] for t in dict.fromkeys(vocabulary)
                    if t in token_keys and token_keys[t]
                )
            if len(group) >= 2 and not any(df <= 2 for df in group.values()):
                requirements.append(set().union(*(token_keys[token] for token in group)))
        witnesses: List[str] = []
        pending = list(requirements)
        while pending and len(witnesses) < cap:
            # max() keeps the first RRF-ranked key on equal coverage.
            best = max(eligible, key=lambda key: sum(key in r for r in pending), default=None)
            if best is None or not any(best in r for r in pending):
                break
            witnesses.append(best)
            pending = [r for r in pending if best not in r]
        selected = (witnesses + [key for key in selected if key not in witnesses])[:cap]

        # Candidate support is insufficient if deduplication or a hard budget
        # removed it. Re-evaluate on exactly the payload about to be released.
        blobs = [_item_text_blob(best_item[key]) for key in selected if best_source[key] not in context_sources]
        selected_vetoes = [
            _veto_for(i, group, contents[i], note=False) for i, group in enumerate(groups)
        ]
        if all(veto is not None for veto in selected_vetoes):
            if ledger is not None:
                ledger.empty(
                    _N.CAUSE_GATE_VETOED, stage=_N.STAGE_RARE_GATE,
                    reason="selected_evidence_unsupported", dropped=len(selected),
                )
            return []

    fused: List[Dict[str, Any]] = []
    for key in selected:
        item = best_item[key]
        item["relevance_score"] = round(scores[key] / max_score, 4)
        item["fusion_sources"] = sorted(set(contributors.get(key) or []))
        fused.append(item)
    return fused


def _off_limits_view() -> str:
    """Which Off-limits entries this request's reads see (`off_limits_view.for_request`).

    Everything this pipeline returns goes to whoever made the request. For the owner himself, his app or his own
    outside client under his own key, an entry the upgrade carried and he has not acted on is not there: nothing is
    dropped, emptied or stamped on its account. For every caller the node cannot take for its owner, and for the
    routine lane, every entry is read, as before. Decided here, from the request's own channel-verified principal,
    by each filter below that reads the list: none of them takes it from a caller."""
    from ..features.lifecycle.off_limits_view import for_request

    return for_request()


#: The routine lane's rule for what is carried and waiting, built once for one retrieval (`_carried_items`).
_CARRIED_ITEMS: "ContextVar[Optional[Dict[int, Any]]]" = ContextVar("_carried_items", default=None)


def _carried_items(conn: Optional[Any]) -> Optional[Any]:
    """On the routine lane only: what is carried and waiting, to be applied to each item apart, the way the share
    doors match it (`blackhole_guard.CarriedItems`). None for every other caller, and for a routine while nothing
    is carried; every reader below then does exactly what it did before.

    A routine's result goes to the owner and may be mailed to other people, so an entry the upgrade carried is
    still withheld from it. What changed (the fourth round, 7 Oct 2026) is HOW: such an entry no longer answers
    "one carried person, so nothing" (`_derived_floor_applies`), and it is no longer found as a bare substring of
    whatever an item serialises to; it is looked for in each item by its ids and by the share boundary's own
    matcher. RAISES when something is carried and that cannot be built: no caller reads that as "nothing"."""
    if conn is None:
        return None
    from ..features.lifecycle.blackhole_guard import carried_items_for_routine

    built = _CARRIED_ITEMS.get()
    if built is None:
        return carried_items_for_routine(conn)
    if id(conn) not in built:
        built[id(conn)] = carried_items_for_routine(conn)
    return built[id(conn)]


def _name_scan_view(carried: Optional[Any]) -> str:
    """The view the pipeline's NAME SCAN reads: the request's own, except on the routine lane while something is
    carried, where the scan reads the entries the owner made (FULL) and `carried` is asked about each item for the
    rest. Ids are not narrowed: every id filter keeps reading `_off_limits_view()`."""
    if carried is None:
        return _off_limits_view()
    from ..features.lifecycle.blackhole import FULL

    return FULL


def _derived_floor_applies(conn: Any) -> bool:
    """Whether the derived modes are closed to this request.

    BL-112 (2), the owner's ruling of 8 Oct 2026: an Off-limits ENTRY no longer closes them. Until then one entry the
    owner made gave every caller but his app (his outside AI client, his routines) no summaries at all; his rule is
    that only the protected items are hidden. Its items are now withheld one by one, from every list of the answer
    (`_entries_items`), and the rest is released. They are still closed: while any record is protected (the floor's
    own reason: derived intelligence has incomplete input lineage, and a protected record has no name to look for);
    for a caller that is neither the owner nor the routine lane while an entry is carried and waiting (such a caller
    reads it whole, as before); and whenever a rule cannot be built."""
    from ..features.lifecycle.blackhole import OWNER
    from ..features.lifecycle.blackhole_guard import BlackholeGuard, CallerClass, anything_is_carried

    view = _off_limits_view()
    guard = BlackholeGuard(conn, caller_class=CallerClass.GRANTEE, view=view)
    if not guard.active:
        return False
    try:
        if guard.has_record_protections():
            return True
        if _carried_items(conn) is None and view != OWNER and anything_is_carried(conn):
            return True
        _entries_items(conn)                          # built here so that a rule that cannot be built closes them
        return False
    except Exception:  # noqa: BLE001 -- what cannot be applied item by item closes the modes, as before
        return True


def _entries_items(conn: Optional[Any]) -> Optional[Any]:
    """The rule for the Off-limits entries this request reads, applied to each item of the answer
    (`blackhole_guard.entries_items`), built once for one retrieval. None when no entry is Off-limits for it. RAISES
    when there is one and the rule cannot be built."""
    if conn is None:
        return None
    from ..features.lifecycle.blackhole_guard import entries_items

    view = _off_limits_view()
    built = _CARRIED_ITEMS.get()
    if built is None:
        return entries_items(conn, view)
    key = ("entries", id(conn), view)
    if key not in built:
        built[key] = entries_items(conn, view)
    return built[key]


def _values_text(value: Any) -> str:
    """Every string VALUE reachable in an item, keys left out: what an identifier is looked for in."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return " ".join(filter(None, (_values_text(child) for child in value.values())))
    if isinstance(value, (list, tuple, set)):
        return " ".join(filter(None, (_values_text(child) for child in value)))
    if value is None or isinstance(value, (bool, int, float)):
        return ""
    return str(value)


#: Where a summary item keeps the id of the canonical row behind it. The same tuple
#: the exclusion filter matches on, for the same reason: one row shape, many lanes.
_BLACKHOLE_RECORD_ID_KEYS = ("record_id", "message_id", "id", "canonical_record_id")
#: Where it keeps the entity it arrived by. The entity lane sets this explicitly.
_BLACKHOLE_ENTITY_ID_KEYS = ("entity_id", "subject_entity_id", "object_entity_id")


def _blackhole_blocked_record_ids(conn: Optional[Any]) -> Set[str]:
    """Canonical records linked to a protected entity, by id rather than by name.

    The name scan is a floor: it can only catch a row that SAYS the name. The
    entity lane's entire purpose is reaching rows that do not — it finds them
    through `entity_mentions` — so on that lane the scan is structurally the
    wrong instrument, and a black-holed entity's thread record sailed through it
    with the body correctly withheld and `record_id`, `entity_id`,
    `canonical_table` and `event_at` intact. That is the disclosure tier holding
    while the black hole fails: the caller learned the entity exists, which is
    the one thing D5 says must be impossible.

    `BlackholeGuard` already answers the id half exactly, from the same mention
    join the lane used to find the row. It is asked here rather than re-derived.

    The guard is built as a GRANTEE deliberately: this returns the FULL blocked
    set and the owner/non-owner split is the caller's, because the owner needs
    the same set to stamp with and a guard that `sees_everything` returns none.
    """
    if conn is None:
        return set()
    from ..features.lifecycle.blackhole_guard import BlackholeGuard, CallerClass

    return BlackholeGuard(conn, caller_class=CallerClass.GRANTEE, view=_off_limits_view()).blocked_record_ids()


def _blackhole_policy_for_summary(
    items: List[Dict[str, Any]],
    *,
    conn: Optional[Any],
    disclosure_tier: str,
    fail_closed: bool = False,
) -> List[Dict[str, Any]]:
    """Apply the entity black hole to assembled summary items.

    This is the grantee-facing pipeline, so the rule splits on who is asking:

    * **Not `owner_raw`** — a grantee. Items touching a protected entity are
      dropped outright. `resolve_disclosure_tier` never elevates a grantee to
      `owner_raw`, so this tier check is a sound proxy for "not the owner".
    * **`owner_raw`** — the owner or something running as them (a routine).
      Items are kept, because the owner is entitled to them, but each protected
      item is stamped `blackhole_protected`. That stamp is the taint feed the
      control plane needs: it cannot detect protected content itself, and
      without it Gate C on the BYOK route can never fire.

    "Touching" is decided by two instruments, and the id half runs first because
    it is the exact one:

    1. **id** — the row's record id is in `blocked_record_ids()`, or it carries a
       protected `entity_id`. This catches a row that never says the name, which
       is precisely what the entity lane retrieves.
    2. **name** — a scan of the item's prose. This catches a name the resolver
       never bound to an id, which no join can see.

    Neither is sufficient alone, which is why both run. This is the wrapper every
    build path exits through, so it is also the backstop for the lanes that do
    not filter at source.
    """
    from ..principal import OWNER_APP, current_principal

    owner_view = str(disclosure_tier or "") == "owner_raw" and getattr(current_principal(), "cls", None) == OWNER_APP
    if conn is None or not items:
        return items
    try:
        from ..features.lifecycle.blackhole import (
            blackholed_entity_ids,
            normalize_entity_name,
            off_limits_terms,
        )
    except Exception:  # noqa: BLE001
        if fail_closed:
            raise
        return items
    try:
        view = _off_limits_view()
        # On the routine lane an entry that is carried and waiting is not looked for by the
        # name scan below (`OffLimitsTerms` over the serialised item): `carried` is asked about
        # each item instead, by its ids and with the share boundary's own matcher.
        carried = _carried_items(conn)
        terms = off_limits_terms(conn, view=_name_scan_view(carried))
        blocked_ids = blackholed_entity_ids(conn, view=view)
        blocked_records = _blackhole_blocked_record_ids(conn)
    except Exception:  # noqa: BLE001
        # A store that cannot answer must not silently serve protected content
        # to a grantee; the owner's own path is unaffected, unless the caller
        # asks for `fail_closed` (the bench: an unstamped slate would reach the
        # control plane's hosted-model gate with no taint to read).
        if owner_view and not fail_closed:
            return items
        raise
    if not terms and not blocked_ids and not blocked_records and carried is None:
        return items

    kept: List[Dict[str, Any]] = []
    for item in items:
        hit = _blackhole_id_hit(item, blocked_records, blocked_ids)
        if not hit:
            # Payload projections evolve. Protect all nested prose (including
            # group_key/value_struct/source_refs), not only old display fields.
            # A name is looked for in the whole serialised item and in its values
            # (BL-112: under 4 characters as whole words, longer anywhere). A handle,
            # a username or an id is looked for only as itself and only in the item's
            # values (`OffLimitsTerms`): every item's own keys spell short ones.
            blob = normalize_entity_name(json.dumps(item, ensure_ascii=False, default=str))
            hit = bool(blob) and terms.found_in(blob, values=normalize_entity_name(_values_text(item)))
        if not hit and carried is not None:
            hit = carried.names(item)
        if not hit:
            kept.append(item)
            continue
        if owner_view:
            kept.append({**item, "blackhole_protected": True})
    return kept


def _blackhole_id_hit(
    item: Dict[str, Any], blocked_records: Set[str], blocked_entities: Set[str]
) -> bool:
    """Does this item point at a protected entity by an id it carries?"""
    def nested_hit(value):
        if isinstance(value, dict):
            return any(nested_hit(v) for v in value.values())
        if isinstance(value, (list, tuple)):
            return any(nested_hit(v) for v in value)
        return isinstance(value, str) and (value in blocked_records or value in blocked_entities)

    if nested_hit(item):
        return True
    for key in _BLACKHOLE_RECORD_ID_KEYS:
        value = item.get(key)
        if value is not None and str(value) in blocked_records:
            return True
    for key in _BLACKHOLE_ENTITY_ID_KEYS:
        value = item.get(key)
        if value is not None and str(value) in blocked_entities:
            return True
    return False


_CLUSTER_TEXT_KEYS = ("label", "centroid_preview", "term_label")


def _cluster_text_blob(cluster: Dict[str, Any]) -> str:
    """Every string a cluster hands a caller.

    A cluster row carries no entity id — the label IS the name — so the scan
    has to cover the prose the labeler wrote (`label`, `centroid_preview`), the
    deterministic label kept beside it, and `label_terms`, which are lifted
    verbatim from member text and would otherwise carry the name past a filter
    that only read the label.
    """
    parts = [str(cluster.get(key) or "") for key in _CLUSTER_TEXT_KEYS]
    metadata = cluster.get("metadata")
    if isinstance(metadata, dict):
        parts.append(str(metadata.get("term_label") or ""))
    parts.extend(str(term) for term in (cluster.get("label_terms") or []))
    parts.extend(str(alias) for alias in (cluster.get("query_aliases") or []))
    return " ".join(parts).lower()


def _blackhole_policy_for_clusters(
    clusters: List[Dict[str, Any]],
    *,
    conn: Optional[Any],
    disclosure_tier: str,
) -> List[Dict[str, Any]]:
    """Apply the entity black hole to topic clusters in the retrieval packet.

    Same split as `_blackhole_policy_for_summary`, applied to a surface the
    summary policy never saw: `packet["topic_clusters"]` is assembled from
    `load_topic_clusters_for_query` and attached directly, so a cluster named
    after a protected entity reached every grantee and MCP caller no matter
    what the summary items did.

    The labeler refuses to mint a protected name and the rebuild withdraws the
    ones written before protection, so on a healthy node this filter has
    nothing to catch. It is here because those are producer-side guarantees:
    they hold for labels this build wrote, not for a row that predates the
    rebuild, arrives by restore, or is written by an older node against the
    same database.
    """
    from ..principal import OWNER_APP, current_principal

    owner_view = str(disclosure_tier or "") == "owner_raw" and getattr(current_principal(), "cls", None) == OWNER_APP
    if conn is None or not clusters:
        return clusters
    try:
        from ..features.lifecycle.blackhole import (
            normalize_entity_name,
            off_limits_terms,
        )
    except Exception:  # noqa: BLE001
        return clusters
    try:
        carried = _carried_items(conn)                # the routine lane's rule: see the summary policy
        terms = off_limits_terms(conn, view=_name_scan_view(carried))
    except Exception:  # noqa: BLE001
        # Same fail-closed rule as the summary policy: a store that cannot
        # answer must not serve protected content to a grantee.
        if owner_view:
            return clusters
        raise
    if not terms and carried is None:
        return clusters

    kept: List[Dict[str, Any]] = []
    for cluster in clusters:
        blob = normalize_entity_name(_cluster_text_blob(cluster))
        hit = bool(blob) and terms.found_in(blob)
        if not hit and carried is not None:
            hit = carried.names(cluster)
        if not hit:
            kept.append(cluster)
            continue
        if owner_view:
            kept.append({**cluster, "blackhole_protected": True})
    return kept


def _build_summary_items(
    *,
    needle_text: str = "",
    needle_parts: Optional[List[str]] = None,
    manifest: ScopeResolutionManifest,
    adapters: AdapterBundle,
    query_text: str,
    semantic_hits: List[Dict[str, Any]],
    ranked_clusters: List[Dict[str, Any]],
    derived_hits: Optional[List[Dict[str, Any]]] = None,
    installed_source_ids: Optional[List[str]] = None,
    disclosure_tier: str = "owner_raw",
    plan=None,
    now: Optional[datetime] = None,
    ledger: Optional[Any] = None,
    thread_sink: Optional[Dict[str, Any]] = None,
    commitment_sink: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Assemble summary items, then apply the black-hole policy to every exit.

    The policy is applied here rather than inside the builder because the
    builder has two return paths (fused and unfused); wrapping is the only way
    to be sure a future third path cannot bypass it.
    """
    items = _build_summary_items_unfiltered(
        needle_text=needle_text,
        needle_parts=needle_parts,
        manifest=manifest,
        adapters=adapters,
        query_text=query_text,
        semantic_hits=semantic_hits,
        ranked_clusters=ranked_clusters,
        derived_hits=derived_hits,
        installed_source_ids=installed_source_ids,
        disclosure_tier=disclosure_tier,
        plan=plan,
        now=now,
        ledger=ledger,
        thread_sink=thread_sink,
        commitment_sink=commitment_sink,
    )
    kept = _blackhole_policy_for_summary(
        items,
        conn=getattr(adapters.signal, "_conn", None),
        disclosure_tier=disclosure_tier,
    )
    dropped = len(items) - len(kept)
    # THE RECEIPT IS THE LEAK. Every other stage here owes the caller an account of
    # why their answer got smaller, and this one owes them the opposite. `as_public()`
    # leaves the node, so a line reading `stage=disclosure, action=dropped_items,
    # reason=blackhole_policy, dropped=1` tells a grantee — in a closed-set slug whose
    # meaning the protocol guarantees — that the entity they asked about exists, has
    # records, and is being kept from them. `empty(scope_denied)` says it louder: not
    # "nothing matched" but "you were refused". That converts hiding-by-absence into
    # hiding-by-denial, which is the single thing D5 rules out, and it is the reason
    # `BlackholeGuard` returns empty rows rather than raising.
    #
    # It is only ever emitted in the leaking direction: the owner keeps every row and
    # gets it stamped instead, so `dropped` is 0 on their side and there is nothing to
    # report anyway. Non-owners get the debug line, which stays on the node.
    if dropped > 0:
        if str(disclosure_tier or "") != "owner_raw":
            logger.debug("blackhole policy withheld %d summary item(s)", dropped)
        elif ledger is not None:
            ledger.record(
                _N.STAGE_DISCLOSURE, "dropped_items", "blackhole_policy", dropped=dropped
            )
    return kept


def _build_summary_items_unfiltered(
    *,
    needle_text: str = "",
    needle_parts: Optional[List[str]] = None,
    manifest: ScopeResolutionManifest,
    adapters: AdapterBundle,
    query_text: str,
    semantic_hits: List[Dict[str, Any]],
    ranked_clusters: List[Dict[str, Any]],
    derived_hits: Optional[List[Dict[str, Any]]] = None,
    installed_source_ids: Optional[List[str]] = None,
    disclosure_tier: str = "owner_raw",
    plan=None,
    now: Optional[datetime] = None,
    ledger: Optional[Any] = None,
    thread_sink: Optional[Dict[str, Any]] = None,
    commitment_sink: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    from ..features.signal.vector_settings import (
        derived_share_max,
        evidence_shaping_enabled,
        fusion_rrf_enabled,
        fusion_vector_head,
        vector_evidence_min,
    )

    hit_record_ids = {str(h.get("record_id")) for h in semantic_hits if h.get("record_id")}
    prefer_goals = "user_goals" in (manifest.signal_objects or [])
    work_scope = manifest.scope_id == "work_context:read"
    # The coding tools' scope (CONTRACTS.md §2.5) reads the same table and ranks the same way; it is a
    # separate scope so no existing grant widens (security finding 7), not a separate retrieval.
    ai_scope = manifest.scope_id in ("ai_conversations:read", "ai_coding_sessions:read")
    source_ids = _resolve_source_ids(manifest, installed_source_ids)
    from .overheard import (
        OVERHEARD_SOURCE_ID,
        OVERHEARD_TABLE,
        is_overheard_scope,
        query_admits_overheard,
    )

    overheard_ok = query_admits_overheard(
        query_text, str(getattr(manifest, "scope_id", "") or ""), plan
    )
    if overheard_ok and OVERHEARD_SOURCE_ID not in source_ids:
        source_ids = [*source_ids, OVERHEARD_SOURCE_ID]

    first_person = bool(getattr(plan, "first_person_intent", False)) if plan else False
    belief_intent = bool(getattr(plan, "first_person_belief", False)) if plan else False
    interaction_browse = bool(getattr(plan, "interaction_browse", False)) if plan else False
    owner_cache: Dict[str, Optional[bool]] = {}

    # The query's own connection — goal/brief contributors must read the same
    # database the query targets (the global singleton may point elsewhere in
    # multi-db verification runs and seeded evals).
    bundle_conn = getattr(adapters.signal, "_conn", None)

    # P1.5: the owner's exposure-profile visibility toggle (per-node
    # engine_config, default ON). When OFF, exposure-ledger stats
    # ("activity.visits.by_title") and exposure-only interest items are
    # suppressed for EVERY query (the owner opted out of the surface), not just
    # labeled. Read against the query's own connection so verification runs hit
    # the right node.
    try:
        from ..config.settings import exposure_profile_visible as _exposure_visible

        exposure_visible = _exposure_visible(bundle_conn)
    except Exception as exc:  # noqa: BLE001 — a read failure must not break retrieval
        logger.debug("exposure-profile visibility read skipped: %s", exc)
        exposure_visible = True

    from .planner import is_dated_activity_query
    activity_window = (getattr(plan, "time_range", None) if plan else None) if (
        disclosure_tier == "owner_raw" and is_dated_activity_query(query_text)
    ) else None

    # Specific-ask detection: the discriminative (rare-in-corpus) content tokens
    # of the query. If the query carries these and nothing matches them, the
    # honest result is empty — see the rare gate in _rrf_fuse_summary_lists.
    query_tokens = _query_tokens(needle_text or query_text)
    residual_tokens = _residual_content_tokens(query_tokens)
    rare_query_tokens = _rare_tokens(bundle_conn, residual_tokens)
    if first_person and rare_query_tokens:
        # The head-nouns of a first-person ask ("hobbies", "opinion", "people
        # I talk to") are answer-shape, not row content — they must not veto
        # an answer the derived layers hold without containing the word.
        rare_query_tokens = {
            t: df
            for t, df in rare_query_tokens.items()
            if t not in _FIRST_PERSON_SHAPE_TOKENS
        }
    if overheard_ok and rare_query_tokens:
        from .overheard import OVERHEARD_SHAPE_TOKENS

        rare_query_tokens = {
            t: df
            for t, df in rare_query_tokens.items()
            if t not in OVERHEARD_SHAPE_TOKENS
        }
    # The same needles, split per part, for the gates below. One df pass over the
    # union — the flat set above stays exactly what it was, so a single-part request
    # produces one group holding the identical tokens.
    needle_groups = _needle_token_groups(needle_text or query_text, needle_parts)
    rare_groups = _rare_token_groups(bundle_conn, needle_groups)
    if first_person and rare_groups:
        rare_groups = [
            {t: df for t, df in group.items() if t not in _FIRST_PERSON_SHAPE_TOKENS}
            for group in rare_groups
        ]
    if overheard_ok and rare_groups:
        from .overheard import OVERHEARD_SHAPE_TOKENS

        rare_groups = [
            {t: df for t, df in group.items() if t not in OVERHEARD_SHAPE_TOKENS}
            for group in rare_groups
        ]

    # Q1: "what did I say I'd do … and did I actually do it". Detected once, here, and
    # threaded — it widens the goal gate below and switches the per-goal evidence join on.
    commitment_intent = bool(query_text) and _commitment_intent(query_text)

    goal_items: List[Dict[str, Any]] = []
    if prefer_goals or work_scope:
        # Goals are owner-authored artifacts; the scope's authorization list
        # (default_source_ids) is the right boundary, NOT the runtime-install
        # subset. A bundled source can hold authored goals (chatgpt_file_
        # ingestion) while only a sibling variant (chatgpt_ui_conversation) has
        # an install row — install-gating would then hide the owner's own goals.
        goal_source_ids = [
            str(s).strip() for s in (manifest.default_source_ids or []) if str(s).strip()
        ] or (source_ids or None)
        goal_items = _load_user_goal_summaries(
            query_text,
            source_ids=goal_source_ids or None,
            conn=bundle_conn,
            time_range=getattr(plan, "time_range", None) if plan else None,
            goal_intent=commitment_intent,
        )

    canonical_items = _load_canonical_summary_items(
        manifest=manifest,
        adapters=adapters,
        query_text=query_text,
        source_ids=source_ids,
        disclosure_tier=disclosure_tier,
        rare_query_tokens=rare_query_tokens,
        rare_query_token_groups=rare_groups,
        plan=plan,
        conn=bundle_conn,
        exposure_visible=exposure_visible,
        ledger=ledger,
    )
    overheard_items: List[Dict[str, Any]] = []
    if overheard_ok:
        overheard_items = _load_overheard_caption_items(
            manifest=manifest,
            adapters=adapters,
            query_text=query_text,
            source_ids=source_ids,
            disclosure_tier=disclosure_tier,
            rare_query_tokens=rare_query_tokens,
            rare_query_token_groups=rare_groups,
            plan=plan,
            conn=bundle_conn,
            exposure_visible=exposure_visible,
            ledger=ledger,
        )
        # Captions belong on the overheard lane (fusion floor + ambient
        # stamps). Leaving them in `canonical` on transcripts:read let
        # owner "research" browse stats (weight 2.0, no floor) occupy
        # the packet and drop the needle (TX-L2).
        canonical_items = [
            item
            for item in canonical_items
            if "transcript_segments" not in str(item.get("retrieval_source") or "")
        ]
    _canonical_before_window = len(canonical_items)
    canonical_items = _prefer_time_window(
        canonical_items, getattr(plan, "time_range", None) if plan else None
    )
    if ledger is not None and len(canonical_items) < _canonical_before_window:
        # The soft window kept only the in-range rows. Nothing was lost that the
        # owner asked for, but the search DID get smaller and the count says by how much.
        ledger.record(
            _N.STAGE_PLANNER,
            "windowed",
            "prefer_time_window",
            dropped=_canonical_before_window - len(canonical_items),
        )

    # transcripts:read is caption evidence only. Owner browse stats, goals,
    # and ChatGPT facts must not occupy the packet — "research" in a
    # transcript ask is the caption needle, not Research.gov visits.
    if is_overheard_scope(str(getattr(manifest, "scope_id", "") or "")):
        overheard_items = _prefer_time_window(
            overheard_items, getattr(plan, "time_range", None) if plan else None
        )
        overheard_items.sort(
            key=lambda item: float(item.get("relevance_score") or 0.0), reverse=True
        )
        return overheard_items[:_SUMMARY_ITEM_CAP]

    # Interaction browse ("who do I talk to"): contacts + co-participation
    # edges. Contacts alone greened IMB7 as a workaround (mention-only names
    # have no contact row). P3.2 adds communicates_with neighbors of self so
    # talked-to answers survive without the contacts lane and still exclude
    # mention-only third parties (Odile).
    interaction_items: List[Dict[str, Any]] = []
    if first_person and interaction_browse:
        seen_names: set[str] = set()
        # Below the owner's tier this lane reads only what the grant covers. It listed
        # `contacts` under any scope, so a `messages:read` grantee asking "who do I talk to"
        # was handed contact names from a table that grant never named. Contacts now need
        # `contacts` in the manifest (the scope ceiling every canonical lane keeps), and the
        # relationship-graph names below are the owner's, as in `graph_lane`.
        owner_tier = str(disclosure_tier or "") == "owner_raw"
        try:
            contact_rows = (
                _list_canonical_rows(
                    adapters, "contacts", source_ids=source_ids, limit=30,
                    disclosure_tier=disclosure_tier,
                )
                if owner_tier or "contacts" in (manifest.canonical_tables or [])
                else []
            )
        except Exception as exc:
            logger.debug("interaction contact browse skipped: %s", exc)
            contact_rows = []
        for row in contact_rows:
            if row.get("is_self") in (1, True, "1"):
                continue
            name = str(row.get("display_name") or "").strip()
            if not name:
                continue
            key = name.lower()
            if key in seen_names:
                continue
            seen_names.add(key)
            interaction_items.append(
                {
                    "topic": name,
                    "summary_text": f"Contact: {name}",
                    "record_id": row.get("record_id"),
                    "source_id": row.get("source_id"),
                    "relevance_score": 0.75,
                    "retrieval_source": "canonical:contacts",
                }
            )
        if bundle_conn is not None and owner_tier:
            try:
                from ..features.entities.edges import EDGE_COMMUNICATES, top_edges

                self_row = bundle_conn.execute(
                    "SELECT entity_id FROM entities WHERE is_self=1"
                    " ORDER BY (SELECT COUNT(*) FROM signal_objects o"
                    "   WHERE o.object_type='fact' AND o.object_key LIKE"
                    "   'fact:' || entities.entity_id || ':%') DESC, entity_id ASC LIMIT 1"
                ).fetchone()
                if self_row:
                    for edge in top_edges(
                        bundle_conn,
                        str(self_row[0]),
                        edge_type=EDGE_COMMUNICATES,
                        limit=20,
                    ):
                        name = str(edge.get("entity_name") or "").strip()
                        if not name:
                            continue
                        key = name.lower()
                        if key in seen_names:
                            continue
                        seen_names.add(key)
                        interaction_items.append(
                            {
                                "topic": name,
                                "summary_text": f"Talked with: {name}",
                                "record_id": edge.get("entity_id"),
                                "relevance_score": min(
                                    0.85, 0.55 + float(edge.get("weight") or 0.0) * 0.05
                                ),
                                "retrieval_source": "entity_edge:communicates_with",
                            }
                        )
            except Exception as exc:
                logger.debug("interaction edge browse skipped: %s", exc)
        interaction_items = interaction_items[:15]

    brief_dims = list(manifest.primary_dimensions)
    if manifest.scope_id == "activity:read":
        brief_dims.append("Profile")
    # A dimension brief is written by a model from the raw text of every table in its dimension
    # (`features/signal/brief_canonical_loader.py`): no disclosure tier, no NSFW check, no table
    # ceiling, and no disclosure marker on the result. Nothing about it can be shown to be inside
    # a grant, so below the owner's tier it is not served, as the graph and journal-event lanes
    # are not. A brief written from disclosed, unflagged rows of the granted tables could be.
    brief_items = (
        _load_brief_summary_items(brief_dims, conn=bundle_conn)
        if str(disclosure_tier or "") == "owner_raw"
        else []
    )

    # D1.8: role-filtered message_emotions for mood/emotion asks. Declared on
    # messages:read signal_objects; also answers health:read mood questions
    # (journals alone cannot probe the emotions table — see PRV-E1 note).
    emotion_items: List[Dict[str, Any]] = []
    mood_ask = _mood_emotion_intent(query_text)
    emotions_in_scope = (
        "message_emotions" in (manifest.signal_objects or [])
        or manifest.scope_id in ("messages:read", "health:read")
    )
    if mood_ask and emotions_in_scope and bundle_conn is not None:
        emotion_items = _load_emotion_summary_items(bundle_conn)

    # Legacy work-scope employer heuristic (scheduled for deletion once the
    # query planner covers it); contributes ordered items, not fake scores.
    if manifest.scope_id == "work_context:read" and query_text:
        lowered = query_text.lower()
        if any(token in lowered for token in ("employer", "company", "prior", "before", "previous")):
            # The tier is NOT optional here. `_list_canonical_rows` defaults to
            # `owner_raw`, and this was the one call site out of nine that took
            # the default — so a grantee's work-context ask reached this lane's
            # rows at the owner's tier, past the NSFW exclusion and the
            # disclosure-column swap the other eight get for free.
            for row in _list_canonical_rows(
                adapters,
                "profile_records",
                source_ids=source_ids,
                limit=50,
                disclosure_tier=disclosure_tier,
            ):
                if str(row.get("record_type") or "").lower() != "experience":
                    continue
                text = _row_summary_text("profile_records", row, scope_id=manifest.scope_id)
                if not text:
                    continue
                canonical_items.insert(
                    0,
                    {
                        "topic": text[:120],
                        "summary_text": text,
                        "record_id": row.get("record_id"),
                        "relevance_score": 0.94,
                        "retrieval_source": "canonical:profile_records",
                    },
                )

    # Zero-scored clusters are unranked filler, not findings.
    cluster_items = [
        {
            "topic": cluster.get("label"),
            "summary_text": cluster.get("label"),
            "dimension": cluster.get("dimension"),
            "cluster_id": cluster.get("cluster_id"),
            "member_count": cluster.get("member_count"),
            "relevance_score": float(cluster.get("relevance_score") or 0.0),
            "retrieval_source": "cluster",
        }
        for cluster in ranked_clusters
        if float(cluster.get("relevance_score") or 0.0) > 0.0
    ]

    # Vector hits split by strength: a strong hit (cosine ≥ evidence floor) or a
    # lexical match on the query's content tokens is evidence; a weak FTS-OR or
    # low-cosine hit only rides along when real evidence exists.
    evidence_floor = vector_evidence_min()
    vector_items: List[Dict[str, Any]] = []
    vector_context_items: List[Dict[str, Any]] = []
    for hit in semantic_hits:
        # `text_preview` is a 200-char label; `search_text` is the indexed body
        # and sits in the same dict, written by the same insert. Handing the
        # preview to synthesis delivered every long entry cut off mid-sentence
        # while the full text was already in hand — no extra query, no extra
        # cost. The label stays short (it is what the UI shows as the topic);
        # the SUMMARY, which synthesis actually reads, gets the body.
        #
        # The lexical check reads the body too. Matching a content token only
        # within the first 200 characters made "is this hit about the ask?"
        # depend on where in the entry the word happened to fall.
        preview = str(hit.get("text_preview") or "")
        body = str(hit.get("search_text") or "") or preview
        preview_lower = body.lower()
        similarity = float(hit.get("similarity") or 0.0)
        item = {
            "topic": preview,
            "summary_text": body,
            "record_id": hit.get("record_id"),
            "source_id": hit.get("source_id"),
            "signal_dimension": hit.get("signal_dimension"),
            "event_at": hit.get("event_at"),
            "relevance_score": round(similarity, 4),
            "retrieval_source": "vector",
        }
        lexical = any(t in preview_lower for t in residual_tokens)
        if similarity >= evidence_floor or lexical:
            vector_items.append(item)
        else:
            vector_context_items.append(item)

    # The derived layer's own lane. These items are already sentences — the
    # index stores the rendered text, not the object's JSON — so the whole
    # contribution is a re-key, not a second rendering pass. `topic` carries the
    # subject's NAME rather than the sentence: it is what the rare-token gate
    # reads (`_item_text_blob`) and what synthesis shows, and a lane about
    # people that never surfaces a name answers nothing.
    derived_items: List[Dict[str, Any]] = []
    for hit in derived_hits or []:
        # The full rendering, not its 200-char preview: `index_derived_objects`
        # writes both, and a rendering cut mid-clause reads as a truncated
        # thought rather than the sentence the lane exists to hand back.
        text = str(hit.get("search_text") or hit.get("text_preview") or "").strip()
        if not text:
            continue
        object_type = str(hit.get("object_type") or "")
        derived_items.append(
            {
                "topic": str(hit.get("title") or text.splitlines()[-1])[:160],
                "summary_text": text,
                "record_id": hit.get("record_id"),
                "object_type": object_type,
                "object_key": hit.get("object_key"),
                "entity_id": hit.get("entity_id"),
                "disclosure": hit.get("disclosure"),
                "signal_dimension": hit.get("signal_dimension"),
                "relevance_score": round(float(hit.get("similarity") or 0.0), 4),
                "retrieval_source": f"derived:{object_type}" if object_type else "derived_object",
            }
        )

    if first_person and bundle_conn is not None:
        # Owner-authored preference in the vector lane (P3.3): belief/identity
        # asks drop other people's message-backed hits (their words must not
        # become the owner's beliefs); the broader flag re-ranks owner rows
        # first. Non-message-backed hits (journal, activity, …) are exempt.
        def _vec_owner(item: Dict[str, Any]) -> Optional[bool]:
            return _record_owner_authored(
                bundle_conn, str(item.get("record_id") or ""), owner_cache
            )

        if belief_intent:
            # Drop other people's words (author) AND the owner's descriptions of
            # someone else (subject) — both misattribute a belief/interest.
            def _vec_belief_ok(i: Dict[str, Any]) -> bool:
                if _vec_owner(i) is False:
                    return False
                blob = f"{i.get('topic') or ''} {i.get('summary_text') or ''}"
                return not _belief_about_other(blob)

            vector_items = [i for i in vector_items if _vec_belief_ok(i)]
            vector_context_items = [i for i in vector_context_items if _vec_belief_ok(i)]
        vector_items.sort(key=lambda i: _owner_rank(_vec_owner(i)))
        vector_context_items.sort(key=lambda i: _owner_rank(_vec_owner(i)))

    # Minimal-disclosure gate: owner-only facts (e.g. stat_insight aggregates —
    # work rhythms, spend patterns, contact cadence) are dense fingerprints of
    # the person. They are computed unconditionally but only *packaged* for the
    # owner tier, unless the scope manifest explicitly grants "stat_insights".
    fact_items: List[Dict[str, Any]] = []
    for dim in manifest.primary_dimensions:
        dim_key = dim.lower()
        page = adapters.signal.get_by_dimension(dim_key, limit=50, offset=0)
        for fact in page.items:
            if not _fact_disclosure_allowed(fact, disclosure_tier, manifest):
                continue
            label = fact.get("goal_text") or fact.get("summary_text") or fact.get("topic")
            if not label and not fact.get("dimension"):
                continue
            record_id = str(fact.get("record_id") or fact.get("fact_id") or "")
            if hit_record_ids and record_id and record_id not in hit_record_ids and not fact.get("goal_text"):
                continue
            if fact.get("goal_text"):
                # Same rule as the goals contributor: a goal rides on token
                # overlap or explicit goal intent — never as filler. Undated
                # goal texts dodge recency decay and were outranking on-topic
                # evidence on niche queries (C8's top-5).
                goal_lower = str(fact.get("goal_text")).lower()
                tokens_q = _query_tokens(query_text)
                goal_intent = any(term in (query_text or "").lower() for term in _EXTRA_SURFACE_TERMS)
                if tokens_q and not goal_intent and not any(t in goal_lower for t in tokens_q):
                    continue
            score = (
                _goal_relevance(str(fact.get("goal_text")), query_text)
                if fact.get("goal_text")
                else (0.35 if hit_record_ids else 0.1)
            )
            fact_items.append(
                {
                    **{k: v for k, v in fact.items() if k != "content"},
                    "topic": label,
                    "summary_text": label,
                    "relevance_score": round(score, 4),
                    "retrieval_source": "signal_fact",
                }
            )
    # Same time-window preference as the goal lane: dimension facts now carry
    # created_at (and sometimes event_at) — a "yesterday" ask keeps in-window
    # facts when any exist, annotated fallback otherwise.
    fact_items = _prefer_time_window(
        fact_items, getattr(plan, "time_range", None) if plan else None
    )
    fact_items.sort(key=lambda item: float(item.get("relevance_score") or 0.0), reverse=True)
    if first_person:
        # The dimension-dump lane carries raw stat payloads too — the same
        # authored-ledger preference must hold or the exposure/volume twin
        # leaks around the stat lane's selection (IMB6).
        fact_items = _apply_first_person_stat_preference(fact_items)
    if not exposure_visible:
        # P1.5: exposure profile off — drop exposure-ledger stats from the
        # dimension-dump lane too (intent-independent), never just from the
        # first-person path.
        fact_items = _suppress_exposure_ledger_entries(fact_items)

    # Entity spine: link query entities, contribute dossier/mention items.
    # Entity/fact/stat contributors need a raw sqlite handle; reuse the bundle
    # connection resolved above for the goal/brief contributors.
    raw_conn = bundle_conn

    entity_items: List[Dict[str, Any]] = []
    entity_thread_items: List[Dict[str, Any]] = []
    fact_store_items: List[Dict[str, Any]] = []
    graph_items: List[Dict[str, Any]] = []
    journal_items: List[Dict[str, Any]] = []
    if query_text:
        try:
            from ..core.state import get_db_connection
            from ..features.entities.linking import entity_context_items, link_query_entities

            conn = raw_conn if raw_conn is not None else get_db_connection()
            if conn is not None:
                linked = link_query_entities(conn, query_text)
                temporal_shift = getattr(plan, "temporal_shift", None) if plan else None
                # T7 pass-through (B2.2): past-tense asks widen the edge read to
                # closed revisions ("no longer current" marker). `manifest` bounds
                # the mention lane to the grant's tables — the pointer it emits
                # names a table and a record id, which is a disclosure whether or
                # not the record is ever read.
                #
                # The `except TypeError` that used to wrap this call is gone. It
                # guarded a pre-M1 `linking` that cannot exist in this tree, and
                # it would have swallowed exactly the signature error a missing
                # `manifest=` raises — turning a required bound into a silently
                # unbounded lane, which is the defect it sits on top of.
                raw_entity_items = entity_context_items(
                    conn, linked, manifest=manifest, temporal_shift=temporal_shift
                )
                entity_items = [
                    item
                    for item in raw_entity_items
                    if _fact_disclosure_allowed(item, disclosure_tier, manifest)
                ]
                fact_store_items = _load_fact_store_items(
                    conn, query_text, linked, disclosure_tier=disclosure_tier,
                    manifest=manifest,
                    temporal_shift=temporal_shift,
                    as_of=getattr(plan, "as_of", None) if plan else None,
                    activity_time_range=activity_window,
                )
                # P4: the same resolution, one join further. `entity_context_items`
                # above contributes what the graph SAYS about the entity (a dossier
                # line, four mention surfaces); this contributes the entity's actual
                # RECORDS — the thread — which no lane could otherwise reach without
                # the query happening to contain the right word.
                entity_thread_items = _load_entity_thread_items(
                    manifest=manifest,
                    adapters=adapters,
                    conn=conn,
                    linked=linked,
                    query_text=query_text,
                    source_ids=source_ids,
                    disclosure_tier=disclosure_tier,
                    first_person=first_person,
                    belief_intent=belief_intent,
                    exposure_visible=exposure_visible,
                    plan=plan,
                    ledger=ledger,
                    thread_sink=thread_sink,
                )
                # S6: the graph lane — the same resolution, one join outward.
                # `entity_context_items` says what the graph KNOWS about the
                # entity; the thread lane fetches its RECORDS; this contributes
                # its RELATIONS — the edges no lane could previously read. Own
                # try/except: a graph failure must not also kill the thread
                # lane (this block's outer except swallows everything).
                try:
                    from .graph_lane import graph_neighborhood_items

                    anchor_ids, _skipped = _entity_thread_entities(
                        conn, linked, manifest=manifest
                    )
                    graph_items = graph_neighborhood_items(
                        conn,
                        anchor_ids=anchor_ids,
                        anchor_names={
                            str(e.get("entity_id")): str(e.get("canonical_name") or "")
                            for e in linked
                        },
                        scope_id=str(getattr(manifest, "scope_id", "") or ""),
                        manifest=manifest,
                        disclosure_tier=disclosure_tier,
                        ledger=ledger,
                        query_text=query_text,
                        plan=plan,
                    )
                except Exception as graph_exc:  # noqa: BLE001
                    logger.debug("graph lane skipped: %s", graph_exc)
        except Exception as exc:
            logger.debug("entity linking skipped: %s", exc)

    # The lived-event journal lane: the ask itself is the key, so it runs
    # outside the entity-linking block above -- "when did I see a movie" links
    # no entity and would otherwise never reach it. Own try/except: a journal
    # failure must not cost the turn its other lanes.
    try:
        from .journal_event_lane import journal_event_items

        journal_items = journal_event_items(
            bundle_conn,
            query_text=query_text,
            scope_id=str(getattr(manifest, "scope_id", "") or ""),
            manifest=manifest,
            disclosure_tier=disclosure_tier,
            ledger=ledger,
        )
    except Exception as journal_exc:  # noqa: BLE001
        logger.debug("journal event lane skipped: %s", journal_exc)

    # Q1. The per-goal evidence join. Gated on BOTH the commitment question and goals
    # actually being in play, so every other request in the corpus takes the byte-identical
    # path it took before this lane existed — the ranking floor is measured, not assumed.
    commitment_items: List[Dict[str, Any]] = []
    if commitment_intent and goal_items:
        try:
            commitment_items = _load_commitment_evidence_items(
                manifest=manifest,
                adapters=adapters,
                conn=bundle_conn,
                goal_items=goal_items,
                query_text=query_text,
                source_ids=source_ids,
                disclosure_tier=disclosure_tier,
                first_person=first_person,
                belief_intent=belief_intent,
                exposure_visible=exposure_visible,
                plan=plan,
                ledger=ledger,
                sink=commitment_sink,
            )
        except Exception as exc:  # noqa: BLE001 — a join failure must not lose the turn
            logger.debug("commitment evidence lane skipped: %s", exc)

    # The statistics layer is a first-class surface, not an intent special
    # case: frequency questions ("what cities…", "which moods…") often carry
    # no aggregate keyword yet answer best from stat insights, and the loader
    # self-qualifies on token overlap (the rare gate protects negatives). The
    # planner's aggregate flag remains a dimension hint only.
    stat_items: List[Dict[str, Any]] = []
    if query_text:
        try:
            from ..core.state import get_db_connection

            stat_items = _load_stat_insight_items(
                raw_conn if raw_conn is not None else get_db_connection(),
                query_text,
                dimensions=getattr(plan, "dimensions", None) if plan else None,
                disclosure_tier=disclosure_tier,
                manifest=manifest,
                first_person=first_person,
                exposure_visible=exposure_visible,
            )
        except Exception as exc:
            logger.debug("stat insight load skipped: %s", exc)

    if fusion_rrf_enabled():
        recent_items = _load_recent_summary_items(
            raw_conn if raw_conn is not None else _default_conn(),
            source_ids=source_ids or None,
            disclosure_tier=disclosure_tier,
            manifest=manifest,
            time_range=activity_window,
            now=now,
            limit=_SUMMARY_ITEM_CAP * 4 if activity_window else _RECENT_ITEM_LIMIT,
        )
        if belief_intent and bundle_conn is not None:
            # Recency filler must not smuggle other people's message rows into
            # a belief/identity answer either.
            recent_items = [
                i
                for i in recent_items
                if _record_owner_authored(
                    bundle_conn, str(i.get("record_id") or ""), owner_cache
                )
                is not False
            ]
        recency_intent = any(t in (query_text or "").lower() for t in _RECENCY_TERMS)
        # ai_conversations:read's primary evidence is the chat row itself; lift it
        # like work_context so goal/stat lanes (also on that manifest) cannot bury
        # known-item needles when the ask literally contains "goal".
        canonical_weight = 2.0 if (work_scope or ai_scope) else 1.0
        vector_weight = 0.6 if work_scope else 1.0
        # Interest/identity asks ("what are my interests/values/beliefs") want the
        # lanes that SUMMARIZE the owner — dimension briefs, topic clusters, facts —
        # to outrank raw recent chatter: a fresh logistics message ("Williamsburg!
        # Brooklyn") is recency, not identity signal. Down-weight recency + lift the
        # summarizing lanes, but ONLY for a belief/identity ask with no explicit
        # recency intent ("lately" keeps recency strong; general recall is untouched).
        identity_ask = belief_intent and not recency_intent
        recent_weight = 0.4 if identity_ask else 1.0
        brief_weight = 1.6 if identity_ask else 0.8
        cluster_weight = 1.2 if identity_ask else 0.8
        goal_intent = any(
            t in (query_text or "").lower() for t in _EXTRA_SURFACE_TERMS
        )
        # Work / goal-intent asks need authored goals above ambient lanes;
        # modest lift (floor still pins ≥2) for dense "working on" quality.
        goals_weight = 1.4 if goal_items and (work_scope or goal_intent) else 1.0
        emotions_weight = 1.8 if emotion_items and mood_ask else 1.0
        # Cap goals on work "working on" asks so a dense authored-goals corpus
        # cannot monopolize the summary cap (D3: need ≥3 retrieval_sources).
        # Floor below still guarantees ≥2 user_goal items.
        goals_for_fuse = goal_items
        if work_scope and goal_intent and len(goal_items) > _WORK_GOAL_FUSION_CAP:
            goals_for_fuse = goal_items[:_WORK_GOAL_FUSION_CAP]
        # Diversity floors: goals stay pinned on goal-intent; ai_conversations
        # also pins the chat lane so extracted user_goals / Work-dimension stats
        # cannot occupy every slot when the ask is for conversations (C26).
        min_per: Optional[Dict[str, int]] = None
        if goal_items and goal_intent:
            min_per = {"goals": 2}
        if (
            work_scope
            and goal_intent
            and recency_intent
            and recent_items
        ):
            # "lately" / "recently" work asks: keep a recency spine beside goals.
            min_per = dict(min_per or {})
            min_per["recent"] = max(int(min_per.get("recent") or 0), 2)
        if emotion_items and mood_ask:
            min_per = dict(min_per or {})
            min_per["emotions"] = max(int(min_per.get("emotions") or 0), 1)
        if ai_scope and canonical_items:
            min_per = dict(min_per or {})
            min_per["canonical"] = max(int(min_per.get("canonical") or 0), 3)
        # S6: the graph lane only produces items under the scopes that
        # advertise relationship STRUCTURE (relationship_context:read,
        # graph:read) — and on a rich corpus its RRF share at canonical
        # weight loses the top-25 to sixteen content lanes (measured on the
        # owner snapshot: 8 lane items, 0 survivors). Structure is the
        # product there, so it keeps a two-slot spine, same as goals.
        if graph_items:
            min_per = dict(min_per or {})
            min_per["graph"] = max(int(min_per.get("graph") or 0), 2)
        if overheard_items:
            min_per = dict(min_per or {})
            min_per["overheard"] = max(int(min_per.get("overheard") or 0), 2)
        # The participation join: a named person's own thread is the EVIDENCE for
        # "what did we talk about", and at the lane's canonical weight its rows,
        # ranked behind the mention join's, lose the top-25 to a dozen content
        # lanes the same way the graph lane did (measured on the owner snapshot:
        # 16 lane rows, 0 survivors). Reserve a spine for them — up to ten, never
        # more than the lane has — so the thread is read beside the facts about it,
        # not displaced by them.
        participant_rows = sum(
            1 for it in entity_thread_items if it.get("thread_role") == "participant"
        )
        if participant_rows:
            min_per = dict(min_per or {})
            min_per["entity_thread"] = max(
                int(min_per.get("entity_thread") or 0), min(participant_rows, _ENTITY_PARTICIPATION_SPINE)
            )
        # NOTE: cosine similarity must NOT waive the zero-df gate — a strong hit
        # on the generic half of a query ("compiler rewrite") cannot evidence a
        # name the corpus does not contain ("Threnody-7"). The N-lane found
        # exactly this leak when a strong-vector waiver existed here.
        if disclosure_tier == "owner_raw":
            _annotate_owner_ai_threads(canonical_items + entity_thread_items + recent_items + vector_items + goal_items, bundle_conn, now=now)
        fused = _rrf_fuse_summary_lists(
            [
                ("stat_insights", 2.0, stat_items),
                ("facts_store", _facts_lane_weight(), fact_store_items),
                ("entities", 1.5, entity_items),
                # Above the raw vector lane and beside `entities`, because that
                # is what these items ARE: the entity plane's conclusions,
                # reached semantically instead of by the query happening to
                # contain the subject's name. Below `facts_store`, which is the
                # same content addressed exactly rather than by similarity.
                ("derived_objects", 1.5, derived_items),
                # Beside the scope routes, never above them: a thread record is
                # ordinary canonical evidence that arrived by a different key, so
                # it fuses at the canonical lane's own weight.
                ("entity_thread", 1.0, entity_thread_items),
                # S6: edges are ordinary evidence that arrived by the entity
                # key instead of a content key — the same argument as the
                # thread lane, so the same weight: beside the scope routes,
                # never above them.
                ("graph", 1.0, graph_items),
                # Diary rows reached by the ask instead of by a content key --
                # the thread/graph/commitment argument again, so the same
                # weight: beside the scope routes, never above them.
                ("journal_events", 1.0, journal_items),
                ("overheard", 1.2, overheard_items),
                # Q1. Same argument, same weight: evidence for a stated goal is
                # ordinary canonical evidence that arrived keyed to that goal's ids.
                # It is a joined minority lane beside the scope routes, never above
                # them — the mode earns its answer by ATTRIBUTION, not by outranking.
                ("commitment_evidence", 1.0, commitment_items),
                ("goals", goals_weight, goals_for_fuse),
                ("emotions", emotions_weight, emotion_items),
                ("canonical", canonical_weight, canonical_items),
                ("contacts", 1.2, interaction_items),
                ("briefs", brief_weight, brief_items),
                ("clusters", cluster_weight, cluster_items),
                ("vector", vector_weight, vector_items),
                ("vector_context", vector_weight * 0.8, vector_context_items),
                ("signal_facts", 1.0, fact_items),
                ("recent", recent_weight, recent_items),
            ],
            context_sources=frozenset(
                {"briefs", "signal_facts", "vector_context"}
                | (set() if recency_intent else {"recent"})
            ),
            rare_tokens=rare_query_tokens,
            rare_token_groups=rare_groups,
            content_token_groups=needle_groups,
            now=now,
            min_per_source=min_per,
            source_head_guarantees={"canonical": 2} if canonical_items else None,
            goal_cap=_WORK_GOAL_FUSION_CAP if activity_window or (work_scope and goal_intent) else None,
            activity_time_range=activity_window,
            ledger=ledger,
            vector_head=fusion_vector_head(),
            derived_share=derived_share_max() if evidence_shaping_enabled() else None,
        )
        return _annotate_index_message_roles(fused, bundle_conn, manifest, disclosure_tier=disclosure_tier)

    # Legacy path (TOPOS_FUSION_RRF=off): incomparable absolute scores.
    for item in entity_items + fact_store_items + stat_items:
        item.setdefault("relevance_score", 0.9)
    items = (
        stat_items
        + fact_store_items
        + entity_items
        + derived_items
        + entity_thread_items
        + graph_items
        + journal_items
        + commitment_items
        + goal_items
        + emotion_items
        + canonical_items
        + interaction_items
        + brief_items
        + cluster_items
        + vector_items
        + vector_context_items
        + fact_items
    )
    if work_scope:
        for item in items:
            if str(item.get("retrieval_source") or "").startswith("canonical:profile_records"):
                item["relevance_score"] = max(float(item.get("relevance_score") or 0.0), 0.96)
            if str(item.get("retrieval_source") or "") == "vector":
                item["relevance_score"] = round(
                    float(item.get("relevance_score") or 0.0) * _VECTOR_WORK_SCOPE_DAMPEN, 4
                )
    items.sort(key=lambda item: float(item.get("relevance_score") or 0.0), reverse=True)
    if activity_window:
        items = _activity_in_window(items, activity_window)
    return _annotate_index_message_roles(items[:_SUMMARY_ITEM_CAP], bundle_conn, manifest, disclosure_tier=disclosure_tier)


_SAFE_TABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _scope_stores_are_empty(conn: Optional[Any], manifest: ScopeResolutionManifest) -> Optional[bool]:
    """Do the canonical tables backing this scope hold ANY row at all?

    The difference between "you had a quiet week" and "nothing has ever synced here"
    — on this node `calendar_events` and `financial_transactions` both hold zero rows,
    and their empty answer was worded identically to a genuine absence of activity.
    One `SELECT 1 … LIMIT 1` per table, run ONLY when a result already came back
    empty and only when a ledger asked, so no existing caller pays for it.

    `None` when it cannot be determined (no connection, no tables, a failed probe) —
    an unknown must not masquerade as either answer.
    """
    tables = [t for t in (manifest.canonical_tables or []) if _SAFE_TABLE_RE.match(str(t or ""))]
    if conn is None or not tables:
        return None
    seen_any = False
    for table in tables:
        try:
            row = conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
        except Exception as exc:  # noqa: BLE001 — a missing table is not an error here
            logger.debug("store-empty probe skipped for %s: %s", table, exc)
            continue
        seen_any = True
        if row is not None:
            return False
    return False if not seen_any else True


#: Why a scope holds nothing. `store_empty` already separates "nothing has ever been
#: stored" from "you had a quiet week"; these separate the three ways the first happens,
#: because they have three different remedies and only one of them is the owner's to act on.
SUPPLY_NO_SOURCE = "no_source_connected"      # nothing installed feeds this scope
SUPPLY_NEVER_DELIVERED = "connected_never_delivered"  # a feed exists, it has never landed
SUPPLY_DELIVERED_THEN_EMPTIED = "delivered_then_emptied"  # it landed once; the tables are bare now


def _scope_supply_state(
    conn: Optional[Any],
    manifest: ScopeResolutionManifest,
    installed_source_ids: Optional[List[str]] = None,
) -> Optional[str]:
    """WHY does this scope hold nothing? Only meaningful once emptiness is established.

    "Your calendar is empty" is true and useless. The owner needs to know whether to
    connect Google Calendar, wait for a first sync, or go looking for what deleted the
    rows — three different actions behind one identical answer today (doc gap G4, Q6).

    Read from `scope_source_generation`, which records per (scope, source) that data
    actually landed, cross-checked against what this node has installed. `None` when it
    cannot be told — an unknown must not be dressed up as a diagnosis.
    """
    if conn is None:
        return None
    scope_id = str(getattr(manifest, "scope_id", "") or "").strip()
    if not scope_id:
        return None
    try:
        delivered = conn.execute(
            "SELECT 1 FROM scope_source_generation WHERE scope_id = ? AND generation > 0 LIMIT 1",
            (scope_id,),
        ).fetchone()
    except Exception as exc:  # noqa: BLE001 — an older DB without the table is not an error
        logger.debug("supply-state probe skipped for %s: %s", scope_id, exc)
        return None
    if delivered is not None:
        # Rows arrived at some point and the canonical tables are bare now. Never
        # silently call this "not connected" — that sends the owner to re-add a
        # connector that is working.
        return SUPPLY_DELIVERED_THEN_EMPTIED
    # `manifest.default_source_ids` is NOT the feeding list — it is a narrower default,
    # and using it said "no source connected" for a scope with a calendar connector
    # installed. `get_sources_by_scope` is the authority: static registry plus active
    # runtime installs, the same mapping the catalog reports to clients.
    try:
        from ..sources.registry import get_sources_by_scope

        feeds = {str(s).strip() for s in get_sources_by_scope(scope_id) if str(s or "").strip()}
    except Exception as exc:  # noqa: BLE001 — a registry read failure is not a diagnosis
        logger.debug("supply-state feed lookup skipped for %s: %s", scope_id, exc)
        return None
    if not feeds:
        return SUPPLY_NO_SOURCE
    installed = {str(s).strip() for s in (installed_source_ids or []) if str(s or "").strip()}
    if not installed:
        # We know what could feed this scope but not what this node installed. Claiming
        # "nothing connected" from that is a guess, and the owner acts on it.
        return None
    return SUPPLY_NEVER_DELIVERED if (feeds & installed) else SUPPLY_NO_SOURCE


def routing_supply_states(
    installed_source_ids: Optional[List[str]],
    scope_ids: Optional[List[str]] = None,
    *,
    conn: Optional[Any] = None,
) -> Dict[str, str]:
    """Scopes with neither a connected feed nor retained canonical data.

    A disconnected connector does not erase its history. Because this map can
    suppress a query, only a confirmed empty store may lose its route. Unknown
    schema/connection state stays queryable. This is supply, not authorization.
    """
    if conn is None:
        return {}
    installed = {str(s).strip() for s in (installed_source_ids or []) if str(s or "").strip()}
    if not installed:
        return {}
    try:
        from ..sources.registry import get_sources_by_scope
        from .manifest_validation import resolve_scope_manifest

        if scope_ids is None:
            from .scope_registry_loader import list_scopes

            wanted = [str(entry.get("scope_id") or "").strip() for entry in list_scopes()]
        else:
            wanted = [str(s).strip() for s in scope_ids]
    except Exception as exc:  # noqa: BLE001 — a registry read failure is not a diagnosis
        logger.debug("routing supply-state lookup skipped: %s", exc)
        return {}
    out: Dict[str, str] = {}
    for scope_id in wanted:
        if not scope_id:
            continue
        try:
            feeds = {str(s).strip() for s in get_sources_by_scope(scope_id) if str(s or "").strip()}
        except Exception as exc:  # noqa: BLE001
            logger.debug("routing supply-state feeds skipped for %s: %s", scope_id, exc)
            continue
        if not feeds:
            continue
        if not (feeds & installed):
            try:
                manifest = resolve_scope_manifest(scope_id)
                if _scope_stores_are_empty(conn, manifest) is True:
                    out[scope_id] = SUPPLY_NO_SOURCE
            except Exception as exc:  # unknown supply must not suppress retrieval
                logger.debug("routing store probe skipped for %s: %s", scope_id, exc)
    return out


#: The faults the lanes of ONE retrieval swallowed, keyed by lane. `retrieve()` sets it for the
#: length of a retrieval and reads it back at the end; a loader called from anywhere else sees the
#: default None and records nothing, which is how every other caller behaves today.
_LANE_FAULTS: "ContextVar[Optional[Dict[str, str]]]" = ContextVar("_lane_faults", default=None)

#: What a swallowed exception says when a store is not ON this node rather than broken on it. A
#: node that never had an optional store (emotions, complexity, a mention table) has nothing to say
#: about it, and "nothing in your data" is the honest answer, so these stay an absence. Everything
#: else a loader swallows (a locked database, a closed connection, a schema the code does not
#: match, a plain bug) is a lane that could have answered and did not.
_ABSENT_STORE_MARKERS = ("no such table", "no such module")


def _lane_absent(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in _ABSENT_STORE_MARKERS)


def _note_lane_fault(lane: str, exc: BaseException) -> None:
    """Called from every loader's swallowing handler, so a crash stops reading as a lane that
    looked and found nothing. Never raises: it already runs inside an exception handler."""
    logger.debug("%s lane swallowed %s: %s", lane, type(exc).__name__, exc)
    try:
        if _lane_absent(exc):
            return
        faults = _LANE_FAULTS.get()
        if faults is not None:
            faults.setdefault(lane, type(exc).__name__)
    except Exception:  # noqa: BLE001 — bookkeeping must never turn one failure into two
        pass


def _index_jobs_in_flight(conn: Any, source_ids: List[str]) -> bool:
    """Is the node still ingesting or embedding anything this scope reads?

    `pipeline_jobs.status` is one of queued / running / done / failed (`pipeline/job_store.py`),
    and a job carries the `source_id` it is working on. Only the first two mean "not finished
    yet". A node with no such table has nothing in flight, which is the honest answer for every
    fixture and every older database.
    """
    if conn is None or not source_ids:
        return False
    placeholders = ",".join("?" for _ in source_ids)
    try:
        row = conn.execute(
            f"""SELECT 1 FROM pipeline_jobs
                WHERE status IN ('queued', 'running') AND source_id IN ({placeholders})
                LIMIT 1""",
            tuple(source_ids),
        ).fetchone()
    except Exception:
        return False  # no such table on this node: nothing is in flight
    return row is not None


class DefaultSignalRetrievalAdapter:
    """Retrieve minimum necessary data per access mode and manifest."""

    def __init__(self, adapters: AdapterBundle) -> None:
        self._adapters = adapters
        self._last_stores: List[str] = []
        self.retrieve_call_count = 0

    def reset_retrieve_call_count(self) -> None:
        self.retrieve_call_count = 0

    def stores_touched(self) -> List[str]:
        return list(self._last_stores)

    def retrieve(self, request: RetrievalRequest) -> RetrievalBundle:
        """Retrieve, then let an empty result say whether the node is still indexing.

        An empty lane has more than one honest explanation and they are not interchangeable.
        "You never mentioned this" (`gate_vetoed`, `no_match`) and "connect a source"
        (`store_empty`) are both wrong when the rows are already here and the embeddings are not:
        the true answer is "ask again shortly". Embeddings are written by the enrichment path
        AFTER ingestion, so this window is not an edge case — it is where a node sits just after
        its first import, which is exactly when someone asks their first question.

        Kept as a wrapper rather than folded into the stages so it reads once, at the end, off the
        result that actually came back. `_CAUSE_PRECEDENCE` does the rest: `index_incomplete`
        outranks the three explanations above and yields to a denial or a relay failure, which are
        about whether the question ran at all.
        """
        token = _LANE_FAULTS.set({})
        carried_token = _CARRIED_ITEMS.set({})
        try:
            bundle = self._retrieve_bundle(request)
            faults = dict(_LANE_FAULTS.get() or {})
        finally:
            for rule in (_CARRIED_ITEMS.get() or {}).values():
                if rule is not None:
                    rule.close()                      # the rule's own read ends with the retrieval
            _CARRIED_ITEMS.reset(carried_token)
            _LANE_FAULTS.reset(token)
        # A lane that crashed is reported as one, and an empty result it may have caused is not
        # passed off as an absence. Precedence settles it against the index-lag stamp below:
        # `engine_failed` outranks `index_incomplete`.
        try:
            self._stamp_lane_faults(request, bundle, faults)
        except Exception as exc:  # noqa: BLE001 — an explanation must never break a retrieval
            logger.debug("lane-fault stamp skipped: %s", exc)
        try:
            self._stamp_index_lag(request, bundle)
        except Exception as exc:  # noqa: BLE001 — an explanation must never break a retrieval
            logger.debug("index-lag stamp skipped: %s", exc)
        return bundle

    def _retrieve_latest_text(self, request, participant):
        from .latest_exchange import latest_exchange_rows

        manifest = request.manifest
        conn = getattr(self._adapters.signal, "_conn", None)
        sources = _resolve_source_ids(manifest, request.installed_source_ids)
        # Never widen a scope to the messages table or to other connectors.
        sources = [sid for sid in sources if sid in {"imessage", "signal", "sms"}]
        if "conversation_messages" not in (manifest.canonical_tables or []):
            sources = []
        rows, receipt = latest_exchange_rows(
            conn, participant, source_ids=sources, dataset_id=request.dataset_id)
        rows = _apply_filter_manifest_rows(rows, request.filter_manifest)
        items = []
        for row in rows:
            row["record_id"] = row["message_id"]
            if request.access_mode == "raw":
                item = dict(row)
            else:
                item = _canonical_row_to_item(
                    "conversation_messages", row, manifest=manifest,
                    query_text=request.query_text or "", conn=conn, first_person=False,
                    belief_intent=False, exposure_visible=True, role_cache={},
                    display_cache={}, highlight_cache={}, disclosure_tier="owner_raw",
                )
            if item:
                item.update(origin_table="conversation_messages",
                            conversation_id=row["conversation_id"], message_id=row["message_id"])
                items.append(item)
        items = _blackhole_policy_for_summary(items, conn=conn, disclosure_tier="owner_raw")
        key = "rows" if request.access_mode == "raw" else "summaries"
        packet = {"scope_id": manifest.scope_id, "access_mode": request.access_mode,
                  key: items}
        packet = _strip_forbidden(packet, manifest.must_not_retrieve)
        carried = _carried_items(conn)
        if carried is not None:
            packet = carried.withhold_from(packet, text=False)
        exclusion = _enforce_request_exclusions(
            packet, query_text=request.query_text or "", conn=conn, ledger=request.ledger)
        if exclusion:
            packet["exclusion"] = exclusion
        # The ordering receipt must never cite a row removed by a later policy.
        surviving = {str(i.get("record_id")) for i in packet.get(key, [])}
        if receipt.get("latest_record_id") and str(receipt["latest_record_id"]) not in surviving:
            receipt = {"status": "latest_not_visible", "coverage": "stored_messages"}
        packet["latest_exchange"] = receipt
        self._last_stores = ["canonical"]
        return RetrievalBundle(context_packet=packet, stores_touched=self._last_stores,
                               record_counts={key: len(packet.get(key, []))},
                               retrieval_metadata={"retrieval_strategy": "participant_event_time",
                                                   "latest_exchange": receipt})

    def _stamp_lane_faults(
        self, request: RetrievalRequest, bundle: RetrievalBundle, faults: Dict[str, str]
    ) -> None:
        """Every lane that swallowed a real fault gets a ledger entry, and an EMPTY result is
        stamped `engine_failed` instead of being left as an absence.

        Measured 2026-09-09 (`test_lane_fault_injection.py`): with every lane faulted the owner
        was told their data held nothing, and the ledger said nothing about a failure. A lane that
        crashed never looked, so no statement about the owner's data can rest on it. When other
        lanes still answered, the partial failure is recorded and the answer stands.

        Written here at the end, so the entries follow the stages that ran rather than
        interleaving with them. The lane and the exception TYPE ride in `detail`, which is
        local-only; the message never does.
        """
        ledger = request.ledger
        if ledger is None or not faults:
            return
        for lane, error_type in faults.items():
            ledger.record(
                _N.STAGE_RETRIEVAL,
                "emptied",
                "lane_error",
                detail={"lane": lane, "error": error_type},
            )
        packet = bundle.context_packet if isinstance(bundle.context_packet, dict) else {}
        if any(isinstance(v, list) and v for v in packet.values()):
            return
        ledger.empty(_N.CAUSE_ENGINE_FAILED, stage=_N.STAGE_RETRIEVAL, reason="lane_error")

    #: The empties that an in-flight index job explains better than they explain themselves.
    _LAG_EXPLAINS = (_N.CAUSE_GATE_VETOED, _N.CAUSE_NO_MATCH, _N.CAUSE_STORE_EMPTY)

    def _stamp_index_lag(self, request: RetrievalRequest, bundle: RetrievalBundle) -> None:
        ledger = request.ledger
        if ledger is None or ledger.empty_cause not in self._LAG_EXPLAINS:
            return
        packet = bundle.context_packet if isinstance(bundle.context_packet, dict) else {}
        if any(isinstance(v, list) and v for v in packet.values()):
            return  # something came back; the empty cause is not the story
        conn = getattr(self._adapters.signal, "_conn", None)
        sources = [str(s).strip() for s in (request.manifest.default_source_ids or []) if str(s).strip()]
        if conn is None or not sources:
            return
        if not _index_jobs_in_flight(conn, sources):
            return
        ledger.empty(
            _N.CAUSE_INDEX_INCOMPLETE,
            stage=_N.STAGE_RETRIEVAL,
            reason="index_job_in_flight",
        )

    def _retrieve_bundle(self, request: RetrievalRequest) -> RetrievalBundle:
        self.retrieve_call_count += 1
        manifest: ScopeResolutionManifest = request.manifest
        query_text = str(request.query_text or "").strip()
        # What the rare gate treats as discriminative needles. Defaults to the owner's
        # words; a caller that can phrase the SUBJECT better than the request does (home
        # chat, which holds the raw prompt AND the distilled version) may narrow it. The
        # planner, the embeddings and the classifier below deliberately keep query_text.
        needle_text = str(request.needle_text or "").strip() or query_text
        # The same needles PER PART. Empty (every caller that does not opt in) →
        # `_needle_token_groups` yields the single whole-request group, so the gates
        # below behave exactly as they did before multi-needle.
        needle_parts = [
            str(p or "").strip()
            for p in (getattr(request, "needle_parts", None) or [])
            if str(p or "").strip()
        ]
        needle_groups = _needle_token_groups(needle_text, needle_parts)
        #: Optional narrowing ledger — mutated in place by the stages below. `None`
        #: (every caller that does not opt in) leaves this method byte-identical.
        ledger = request.ledger
        if request.skip_retrieval:
            self._last_stores = []
            if ledger is not None:
                ledger.empty(
                    _N.CAUSE_NOT_QUERIED,
                    stage=_N.STAGE_RETRIEVAL,
                    reason="skip_retrieval_requested",
                )
            return RetrievalBundle(context_packet={}, stores_touched=[], record_counts={})

        if not _mode_allowed(request.access_mode, manifest.access_mode_ceiling):
            if ledger is not None:
                ledger.empty(
                    _N.CAUSE_SCOPE_DENIED,
                    stage=_N.STAGE_GRANT,
                    reason="mode_ceiling_exceeded",
                )
            raise RetrievalError("mode_ceiling_exceeded", f"{request.access_mode} exceeds ceiling {manifest.access_mode_ceiling}")

        # Latest exchanges are a relational lookup, not semantic similarity.
        # Only the authenticated owner's raw door may read contact identities.
        from .latest_exchange import latest_text_participant
        participant = latest_text_participant(query_text)
        if (participant and request.owner_mode and request.disclosure_tier == "owner_raw"
                and request.access_mode in ("summary", "raw")):
            return self._retrieve_latest_text(request, participant)

        touched: List[str] = []
        counts: Dict[str, int] = {}
        retrieval_meta: Dict[str, Any] = {
            "retrieval_strategy": "dimension_dump",
            "disclosure_tier": request.disclosure_tier,
        }
        packet: Dict[str, Any] = {"scope_id": manifest.scope_id, "access_mode": request.access_mode}

        # Legacy materialized intelligence has incomplete input lineage. Until
        # each reader can recompute from allowed inputs, exact record protection
        # conservatively withholds these derived modes, before model/vector reads.
        # It is an owner-only safety floor, shared by structured and NL filters.
        # Since BL-112 an Off-limits entry no longer closes them: its items are withheld one by one below.
        entries = None
        if not request.owner_mode and request.access_mode != "raw":
            protection_conn = getattr(self._adapters.signal, "_conn", None)
            if protection_conn is None or _derived_floor_applies(protection_conn):
                if request.access_mode == "inference":
                    packet["scores"] = []
                else:
                    packet.update(answer_type="summary", summaries=[])
                self._last_stores = []
                return RetrievalBundle(context_packet=packet, stores_touched=[], record_counts={})
            entries = _entries_items(protection_conn)
        # BL-112 (2) does not reach the aggregates that have no lineage at all: the attention digests, the time and
        # availability items and band, the complexity summary, the briefs and the topic clusters are each computed over
        # every record, so no item rule can tell whether an Off-limits person's records went into one, and nothing of
        # them names a record. While an entry is Off-limits for this request they stay closed, as the floor kept them.
        unproven_closed = entries is not None

        source_filter = manifest.default_source_id
        source_ids = _resolve_source_ids(manifest, request.installed_source_ids)

        # Q7: the entity-thread lane's tap. Filled during retrieval, drained after the
        # exclusion filter below — never before, so the thread can only ever describe
        # rows that survived every plane. Declared at function scope because the drain
        # is common to all three modes even though only `summary` fills it.
        thread_sink: Dict[str, Any] = {}

        # Q1: the commitment lane's tap, on the same contract and for the same reason.
        # It holds one state per stated goal — the goal's own ids, the evidence rows the
        # per-goal join REACHED, and any refusal that stopped the join before it ran.
        # Reached is not answered: the drain below intersects it with the surviving
        # summaries, so a row the exclusion filter or the black hole removed cannot be
        # cited as progress.
        commitment_sink: Dict[str, Any] = {}

        # One structured parse ahead of retrieval (entities/time/aggregate).
        # The reference instant is threaded, not read from the wall clock here:
        # request.now / TOPOS_QUERY_NOW (eval injection) → None → wall clock
        # inside the planner. Month arithmetic (as-of, "last week") must be
        # reproducible under a pinned now.
        plan = None
        plan_now = _resolve_plan_now(request) or datetime.now(timezone.utc)
        if query_text:
            try:
                from ..core.state import get_db_connection
                from .planner import build_query_plan, query_planner_enabled

                if query_planner_enabled():
                    plan = build_query_plan(get_db_connection(), query_text, now=plan_now)
                    retrieval_meta["query_plan"] = plan.to_meta()
                    if ledger is not None and plan.time_range:
                        # The one stage that already reported its narrowing. It now
                        # reports it in the same shape as the other seven.
                        ledger.record(
                            _N.STAGE_PLANNER,
                            "scoped",
                            "time_range_parsed",
                            detail={"time_range": list(plan.time_range)},
                        )
            except Exception as exc:
                logger.debug("query planner skipped: %s", exc)

        from .overheard import OVERHEARD_SOURCE_ID, query_admits_overheard

        if query_admits_overheard(
            query_text, str(getattr(manifest, "scope_id", "") or ""), plan
        ) and OVERHEARD_SOURCE_ID not in source_ids:
            source_ids = [*source_ids, OVERHEARD_SOURCE_ID]

        # Q3: the window the sentence did not name. Only when the planner found no
        # anchor of its own — an explicit range, a relative phrase, a differenced pair
        # and a point-in-time "in July" all already say which period the owner means,
        # and this mode may not overrule a period they stated. It writes into
        # `plan.time_range`, so every existing consumer (the lanes,
        # `_prefer_time_window`, R2's labelling, the packet's own `time_window` block)
        # sees it through the path it already uses rather than through a second window
        # that only some of them know about.
        derived_window: Optional[DerivedWindow] = None
        if (
            plan is not None
            and not plan.time_range
            and not plan.as_of
            and entity_anchor_intent(query_text)
        ):
            try:
                derived_window = _derive_entity_anchored_window(
                    manifest=manifest,
                    conn=getattr(self._adapters.signal, "_conn", None),
                    query_text=query_text,
                    source_ids=source_ids,
                    disclosure_tier=request.disclosure_tier,
                    ledger=ledger,
                )
            except Exception as exc:  # noqa: BLE001 — a derived window is an extra
                logger.debug("entity-anchored window skipped: %s", exc)
            if derived_window is not None:
                retrieval_meta["entity_window"] = derived_window.as_packet()
                if derived_window.resolved:
                    plan.time_range = derived_window.time_range()
                    retrieval_meta["query_plan"] = plan.to_meta()

        from .planner import is_dated_activity_query
        if plan and plan.time_range and request.disclosure_tier == "owner_raw" and is_dated_activity_query(query_text):
            end = _parse_instant(plan.time_range[1])
            if end is not None and end > plan_now:
                plan.time_range = (plan.time_range[0], plan_now.isoformat())
                retrieval_meta["query_plan"] = plan.to_meta()
        time_range = plan.time_range if plan else None
        # The fourth text. The planner strips TIME framing ("this week") and leaves
        # instructional framing alone, so a structured request embeds its own
        # instructions: measured 2026-08-18, the weekly-report prompt embedded all 315
        # characters of "generate a personal work report … summarize achievements …
        # with any adjustments made", which is a vector query for the shape of a
        # request rather than its subject.
        #
        # `needle_text` is only ever sent when distillation actually removed something,
        # so its presence is the caller saying "this request carried bulk". Absent — a
        # plain question — nothing changes, and the sentence still reaches the encoder,
        # which is what 2026-08-16 measured that it needs.
        semantic_query = query_text
        if needle_text and needle_text != query_text:
            semantic_query = needle_text
            if ledger is not None:
                ledger.record(
                    stage=_N.STAGE_RETRIEVAL,
                    action="rewrote",
                    reason="embedded_subject_not_instruction",
                )
        elif plan and plan.semantic_residual and len(plan.semantic_residual) >= 6:
            semantic_query = plan.semantic_residual

        # The vector/cluster services read the GLOBAL db connection. When this
        # query's adapter bundle targets a different database (seeded eval
        # corpora, multi-db verification), those layers would silently serve
        # another database's content — the cross-db leak class of bce067a.
        global_layers_apply = _bundle_is_global_db(self._adapters)

        semantic_hits: List[Dict[str, Any]] = []
        vector_error: Optional[str] = None
        if query_text and global_layers_apply and request.access_mode in ("summary", "inference"):
            vector_limit = _vector_fetch_limit()
            semantic_hits, vector_error = _semantic_hits(
                semantic_query, source_id=source_filter, time_range=time_range, limit=vector_limit
            )
            if not semantic_hits and time_range:
                # Time scope can starve results (sparse corpora); retry unscoped.
                semantic_hits, vector_error = _semantic_hits(
                    semantic_query, source_id=source_filter, limit=vector_limit
                )
            if not semantic_hits and source_ids:
                for sid in source_ids:
                    if sid == source_filter:
                        continue
                    semantic_hits, vector_error = _semantic_hits(
                        semantic_query, source_id=sid, limit=vector_limit
                    )
                    if semantic_hits:
                        break
            if semantic_hits:
                touched.append("vector")
                retrieval_meta["retrieval_strategy"] = "query_aware"
            elif vector_error:
                logger.debug("vector search unavailable: %s", vector_error)

        if time_range and request.owner_mode:
            semantic_hits = _restore_index_event_clocks(
                semantic_hits, getattr(self._adapters.signal, "_conn", None))

        # The derived layer's own lane, searched SEPARATELY rather than filtered
        # out of the shared result set. Both live in `signal_embeddings`, so one
        # search would make them compete for one top-N — and there are ~350
        # derived rows against ~9,000 raw ones, so the lane that exists to
        # answer "who is close to me" would be starved by whichever messages
        # happened to contain the word "close". Their own `source_id` gives them
        # their own budget; the query embedding is already cached, so the second
        # call costs a filtered scan and no inference.
        derived_hits: List[Dict[str, Any]] = []
        if query_text and global_layers_apply and request.access_mode in ("summary", "inference"):
            from ..features.signal.derived_index import (
                DERIVED_SOURCE_ID,
                is_derived_record_type,
            )
            from ..features.signal.vector_settings import derived_object_index_enabled

            # Raw is raw: `packet["semantic_hits"]` promises dated source rows a
            # consumer can follow back to a connector, and a derived summary is
            # not one. Nothing should reach here (the derived rows carry their
            # own source_id) — this holds if a future writer forgets that.
            semantic_hits = [
                h for h in semantic_hits if not is_derived_record_type(h.get("record_type"))
            ]
            # Below the owner's tier a hit stands only for a row the grant could read itself:
            # its table in the manifest, its row not NSFW-flagged. Filtered here, where the hits
            # are fetched, so the summary items, the packet and the inference projection all
            # see the same list.
            semantic_hits = _index_hits_inside_grant(
                semantic_hits,
                conn=getattr(self._adapters.signal, "_conn", None),
                manifest=manifest,
                disclosure_tier=request.disclosure_tier,
                canonical=self._adapters.canonical,
            )
            # Lane 194: the stored text's hash rode along on the hit for that gate alone. Dropped here at
            # every tier, so the owner's packet is the one it was before the hash was carried.
            semantic_hits = [_without_content_hash(hit) for hit in semantic_hits]
            # TOPOS_EVIDENCE_SHAPING: the wider pool fetched above is cut back to the
            # lane's size here, after the grant filter, so the packet and the fused list
            # see the same hits. Off, this returns the list untouched.
            from . import evidence_shaping

            semantic_hits = evidence_shaping.shape_vector_hits(
                semantic_hits,
                conn=getattr(self._adapters.signal, "_conn", None),
                limit=_SEMANTIC_HIT_LIMIT,
            )
            # NOT `semantic_query`. That is the residual — the query minus the
            # spans the entity and time planes already claimed — and the derived
            # lane is the one lane those spans are the CONTENT of. Measured on
            # this corpus: "who are my parents" links `parents` to a junk
            # 0-mention dossier ("Parents kinfolk"), leaving the residual "who
            # are my", which retrieves generic acquaintances while
            # "dad is my parent" sits at rank 0 of the full-text search.
            # `needle_text` still applies — stripping a bulk instruction is a
            # different operation from stripping the subject.
            derived_query = (
                needle_text if (needle_text and needle_text != query_text) else query_text
            )
            derived_error = None
            if derived_object_index_enabled():
                derived_hits, derived_error = _semantic_hits(
                    derived_query, source_id=DERIVED_SOURCE_ID
                )
            derived_hits = [h for h in derived_hits if is_derived_record_type(h.get("record_type"))]
            if derived_hits and str(request.disclosure_tier or "") != "owner_raw":
                # OWNER TIER ONLY, and not because `_fact_disclosure_allowed`
                # says so — measured 2026-08-26, it says the opposite. A
                # RelationshipEdge maps to the `relationship_edges` grant, which
                # `relationship_context:read` declares, so a grantee at
                # `default_disclosure` asking "who's in my close circle" got the
                # owner's mother, grandmother and closest friends BY NAME. The
                # grantee scrub does not save it: `_redact_pii` removes emails
                # and phone numbers, never names.
                #
                # That declaration was written when nothing emitted names from
                # that store — it granted bands and counts, and this lane is the
                # first thing that would have turned it into a roster. Widening
                # a grant as a side effect of adding a lane is not a decision
                # this change gets to make. The rest of the node already holds
                # this owner-only gate prevents a raw roster in lower tiers.
                #
                # A grantee-facing derived lane is a real thing to want. It
                # needs an aggregate rendering (bands, counts, no names) and its
                # own review, not this filter relaxed.
                #
                # Debug, not ledger: on the leaking direction a stamped receipt
                # is itself the disclosure (see the note in
                # `_build_summary_items`), and the owner never loses a row here.
                logger.debug(
                    "derived-object lane withheld from tier %s (%d item(s))",
                    request.disclosure_tier,
                    len(derived_hits),
                )
                derived_hits = []
            elif derived_hits:
                # Owner tier still honours each object type's own declared
                # grant, so a future relaxation of the line above cannot let a
                # stat-insights grant unlock the relationship graph.
                derived_hits = [
                    h
                    for h in derived_hits
                    if _fact_disclosure_allowed(h, request.disclosure_tier, manifest)
                ]
            if derived_hits:
                touched.append("derived_objects")
                retrieval_meta["derived_objects_returned"] = len(derived_hits)
                retrieval_meta["retrieval_strategy"] = "query_aware"
            elif derived_error:
                logger.debug("derived-object search unavailable: %s", derived_error)

        ranked_clusters: List[Dict[str, Any]] = []
        # Topic clusters are aggregates with no lineage too (review R-N1-151 H1): a cluster quotes its central member's
        # own text (`centroid_preview`) and carries no member record id, so the item rule can judge it only by the names
        # in it, and a message the boundary withholds without naming anyone (a conversation with the person) would be
        # quoted. Closed with the others while an entry is Off-limits for this request.
        if global_layers_apply and request.access_mode in ("summary", "inference") and not unproven_closed:
            ranked_clusters = _load_ranked_clusters(
                query_text,
                primary_dimensions=manifest.primary_dimensions,
                disclosure_tier=request.disclosure_tier,
                manifest=manifest,
                owner_mode=bool(request.owner_mode),
            )
            if ranked_clusters:
                touched.append("topic_clusters")
                if query_text:
                    retrieval_meta["retrieval_strategy"] = "query_aware"
                retrieval_meta["clusters_returned"] = [
                    {
                        "cluster_id": cluster.get("cluster_id"),
                        "relevance_score": cluster.get("relevance_score"),
                        "primary_dimension": cluster.get("primary_dimension") or cluster.get("dimension"),
                    }
                    for cluster in ranked_clusters
                ]
                retrieval_meta["cluster_rank_strategy"] = ranked_clusters[0].get(
                    "cluster_rank_strategy", "term_entity"
                )
                if manifest.primary_dimensions:
                    retrieval_meta["facet_filter_applied"] = list(manifest.primary_dimensions)

        mode = request.access_mode
        if mode == "raw":
            rows: List[Dict[str, Any]] = []
            raw_rare_tokens: List[str] = []
            raw_rare_groups: Optional[List[Dict[str, int]]] = None
            if query_text:
                try:
                    raw_conn_for_df = getattr(self._adapters.signal, "_conn", None)
                    raw_rare_tokens = _rare_tokens(
                        raw_conn_for_df, _residual_content_tokens(_query_tokens(needle_text))
                    )
                    raw_rare_groups = _rare_token_groups(raw_conn_for_df, needle_groups)
                except Exception:
                    raw_rare_tokens = []
                    raw_rare_groups = None
            truncated_tables: List[str] = []
            for table in manifest.canonical_tables:
                table_rows = _route_canonical_rows(
                    self._adapters,
                    table,
                    manifest=manifest,
                    query_text=query_text,
                    source_ids=source_ids,
                    limit=CANONICAL_ROW_CAP + 1,
                    disclosure_tier=request.disclosure_tier,
                    rare_query_tokens=raw_rare_tokens,
                    rare_query_token_groups=raw_rare_groups,
                )
                # Truncation decided BEFORE any downstream filtering: the cap applies
                # to what the store handed back, and a later filter narrowing 101 rows
                # to 3 does not make the underlying read complete.
                if len(table_rows) > CANONICAL_ROW_CAP:
                    truncated_tables.append(table)
                    table_rows = table_rows[:CANONICAL_ROW_CAP]
                if not request.owner_mode:
                    from ..features.lifecycle.blackhole_guard import BlackholeGuard, CallerClass

                    protection_conn = getattr(self._adapters.signal, "_conn", None)
                    table_rows = (BlackholeGuard(protection_conn, caller_class=CallerClass.GRANTEE,
                                                 view=_off_limits_view())
                        .filter_observed_canonical_rows(table_rows, canonical_table=table)
                        if protection_conn is not None else [])
                table_rows = [_redact_row_for_scope(manifest.scope_id, table, row) for row in table_rows]
                touched.append("graph" if table in ("entities", "entity_edges") else "canonical")
                if table == "profile_records" and "certification" in (query_text or "").lower():
                    typed = [
                        row
                        for row in table_rows
                        if str(row.get("record_type") or "").lower() == "certification"
                    ]
                    if typed:
                        table_rows = typed
                if (
                    table == "profile_records"
                    and manifest.scope_id == "work_context:read"
                    and query_text
                    and any(w in query_text.lower() for w in ("prior", "before", "previous", "employer"))
                ):
                    typed = [
                        row
                        for row in table_rows
                        if str(row.get("record_type") or "").lower() == "experience"
                    ]
                    if "topos" in query_text.lower() and "before" in query_text.lower():
                        typed = [
                            row
                            for row in typed
                            if str(row.get("organization") or "").strip().lower() != "topos"
                        ]
                    if typed:
                        table_rows = typed
                # Query-token filtering (incl. calendar date awareness) happened
                # in _route_canonical_rows — SQL-side, over the full table, with
                # no unfiltered-fallback page.
                if query_text and table_rows:
                    retrieval_meta["retrieval_strategy"] = "raw_query_filter"
                table_rows = _apply_filter_manifest_rows(table_rows, request.filter_manifest)
                protection_conn = getattr(self._adapters.signal, "_conn", None)
                if request.owner_mode and protection_conn is not None:
                    from ..features.lifecycle.record_protection import RecordProtectionStore

                    blocked = RecordProtectionStore(protection_conn).blocked_ids(table)
                    table_rows = [{**row, "blackhole_protected": True} if str(row.get("record_id") or row.get("message_id") or "") in blocked else row for row in table_rows]
                if not request.owner_mode:
                    from ..features.lifecycle.record_protection import RecordProtectionStore

                    protection_conn = getattr(self._adapters.signal, "_conn", None)
                    if protection_conn is not None:
                        blocked = RecordProtectionStore(protection_conn).blocked_ids(table)
                        table_rows = [row for row in table_rows if str(row.get("record_id") or row.get("message_id") or "") not in blocked]
                max_rows = int((request.filter_manifest or {}).get("max_rows") or 0)
                if max_rows > 0:
                    if len(table_rows) > max_rows and table not in truncated_tables:
                        truncated_tables.append(table)
                    table_rows = table_rows[:max_rows]
                counts[table] = len(table_rows)
                for row in table_rows:
                    rows.append({"_table": table, **row})
            packet["rows"] = _strip_forbidden(rows, manifest.must_not_retrieve)
            if truncated_tables:
                # Rides inside public_result, the pattern the field contract already
                # documents for empty_cause: a nested field survives every seam
                # without widening required_return.
                packet["truncated"] = {
                    "row_cap": CANONICAL_ROW_CAP,
                    "tables": sorted(truncated_tables),
                    "note": (
                        "More rows exist than were returned. An absence in this result "
                        "is NOT evidence the thing does not exist."
                    ),
                }
                if ledger is not None:
                    ledger.record(_N.STAGE_RETRIEVAL, "capped", "row_cap_reached")
        elif mode == "summary":
            # Query-aware building only applies to actual queries. Ranked
            # clusters load even for browse requests (no query_text), and
            # rerouting those through the query builder starved the dimension
            # summaries lane entirely (p3 regression: summaries=[] and the
            # signal store never touched on browse-mode summary reads).
            if query_text:
                summaries = _build_summary_items(
                    needle_text=needle_text,
                    needle_parts=needle_parts,
                    manifest=manifest,
                    adapters=self._adapters,
                    query_text=query_text,
                    semantic_hits=semantic_hits,
                    ranked_clusters=ranked_clusters,
                    derived_hits=derived_hits,
                    installed_source_ids=request.installed_source_ids,
                    disclosure_tier=request.disclosure_tier,
                    plan=plan,
                    now=plan_now,
                    ledger=ledger,
                    thread_sink=thread_sink,
                    commitment_sink=commitment_sink,
                )
                requested_activity_window = None
                from .planner import is_dated_activity_query
                if plan and plan.time_range and request.owner_mode and is_dated_activity_query(query_text):
                    requested_activity_window = plan.time_range
                    if not summaries and re.search(r"\btoday\b", query_text, re.I) and not re.search(r"\b(?:only|strictly)\b", query_text, re.I):
                        from dataclasses import replace
                        for lookback in (3, 7):
                            effective = ((plan_now.astimezone(timezone.utc) - timedelta(days=lookback)).astimezone(plan_now.tzinfo).isoformat(), plan_now.isoformat())
                            fallback_plan = replace(plan, time_range=effective)
                            summaries = _build_summary_items(
                                needle_text=needle_text, needle_parts=needle_parts, manifest=manifest,
                                adapters=self._adapters, query_text=query_text, semantic_hits=semantic_hits,
                                ranked_clusters=ranked_clusters, derived_hits=derived_hits,
                                installed_source_ids=request.installed_source_ids, disclosure_tier=request.disclosure_tier,
                                plan=fallback_plan, now=plan_now, ledger=ledger,
                                thread_sink=thread_sink, commitment_sink=commitment_sink,
                            )
                            if summaries:
                                plan = fallback_plan
                                retrieval_meta["query_plan"] = plan.to_meta()
                                break
                if summaries:
                    touched.append("signal")
                # S6: the graph store is declared touched when the graph lane
                # actually contributed — the Shortfall probe's assertion target
                # ("Who works on this with me?" must consult the graph, not
                # topic-cluster noise). Checked on items rather than threaded
                # through a sink: the lane's provenance prefix IS the signal.
                if any(
                    str(item.get("retrieval_source") or "").startswith("graph:")
                    for item in summaries
                ):
                    touched.append("graph")
                # Surface the planner's parsed window so synthesis can state
                # which dates were searched ("nothing from 2026-07-16") instead
                # of inferring it from per-item timestamps. Summary mode only:
                # its lanes honor the window; raw/inference do not yet
                # (PLAN_TEMPORAL_COHERENCE.md M5/M6) and must not claim to.
                if plan is not None and (plan.time_range or plan.as_of):
                    window: Dict[str, Any] = {"source": "query_planner"}
                    if plan.time_range:
                        window["from"], window["to"] = plan.time_range
                    if plan.as_of:
                        window["as_of"] = plan.as_of
                    if derived_window is not None and derived_window.resolved:
                        # Q3: say the dates came from the DATA and show the arithmetic
                        # that produced them. A derived window the owner cannot see is
                        # a window they cannot correct, and a wrong one would then
                        # silently shape every lane in the turn — "I think you meant
                        # Aug 4-11" is only a possible sentence if Aug 4-11 is shown.
                        window.update(derived_window.as_packet())
                    # R2: a differenced ask names both sides, and each item says which
                    # side it evidences. Synthesis can then difference them instead of
                    # inferring the split from timestamps it was never told the meaning
                    # of. `from`/`to` above stay the union span, so a consumer that
                    # ignores `windows` sees the period that was actually searched.
                    planned_windows = list(getattr(plan, "time_windows", None) or [])
                    if len(planned_windows) >= 2:
                        from .planner import WINDOW_BASELINE, WINDOW_CURRENT

                        labelled = _label_time_windows(summaries, planned_windows)
                        window["comparison"] = True
                        window["windows"] = [
                            {"label": label, "from": bounds[0], "to": bounds[1]}
                            for label, bounds in zip(
                                (WINDOW_BASELINE, WINDOW_CURRENT), planned_windows
                            )
                        ]
                        retrieval_meta["comparison_windows"] = len(window["windows"])
                        retrieval_meta["comparison_items_labelled"] = labelled
                        if ledger is not None:
                            ledger.record(
                                _N.STAGE_PLANNER,
                                "scoped",
                                "multi_window_comparison",
                                detail={"windows": [list(w) for w in planned_windows]},
                            )
                    if requested_activity_window and requested_activity_window != plan.time_range:
                        window["requested_from"], window["requested_to"] = requested_activity_window
                        window["expanded"] = True
                        window["expansion_reason"] = "No relevant dated activity in the requested day"
                    packet["time_window"] = window
                elif derived_window is not None:
                    # Q3's refusal, published in the same place the window would have
                    # been. An entity with three scattered mentions has no heads-down
                    # period, and the honest answer is that no window could be derived
                    # — which the caller has to be TOLD, or the turn reads as an
                    # ordinary unwindowed search and the refusal becomes invisible.
                    packet["time_window"] = derived_window.as_packet()
            else:
                summaries = []
                for dim in manifest.primary_dimensions:
                    dim_key = dim.lower()
                    page = self._adapters.signal.get_by_dimension(dim_key, limit=50, offset=0)
                    touched.append("signal")
                    for item in page.items:
                        if not _fact_disclosure_allowed(item, request.disclosure_tier, manifest):
                            continue
                        if item.get("summary_text") or item.get("topic") or item.get("dimension"):
                            summaries.append({k: v for k, v in item.items() if k != "content"})
            if manifest.scope_id == "attention:read" and not unproven_closed:
                # Q3: the existing triage, run inside the derived window. The digests
                # are the ones this scope always serves, computed by
                # `features/triage/daily.py` off `triage_verdicts`; the window only
                # decides which days of them answer. Nothing about the triage is
                # recomputed here, which is the point — a second scoring path would
                # be a second set of verdicts to disagree with the first.
                #
                # The window goes to the LOADER, not to a filter over the newest page:
                # asking for five days and keeping the ones that happen to fall inside
                # a six-day window answers a different question than asking for the six.
                attention_conn = getattr(self._adapters.signal, "_conn", None)
                attention_items = _load_attention_summary_items(
                    attention_conn, window=derived_window,
                    disclosure_tier=request.disclosure_tier, manifest=manifest)
                # Still run, and still the authority on what counts as in-window: the
                # loader keeps undated keys deliberately, and this is what decides them.
                # `out_of_window` is expected to be 0 now that the days are selected
                # in SQL; a non-zero value means the predicate and the filter disagreed,
                # and `withheld` below counts it either way (it is held minus served).
                attention_items, out_of_window = _attention_items_in_window(
                    attention_items, derived_window
                )
                if attention_items:
                    summaries = attention_items + list(summaries)
                    touched.append("signal")
                if ledger is not None and derived_window is not None and derived_window.resolved:
                    # What the window actually cost, counted against every digest the
                    # node holds rather than against one page of them. Reporting the
                    # post-filter drop instead would now report ~0 on every windowed
                    # turn — the narrowing did not stop happening when it moved into
                    # the query, it stopped being visible from where it used to be read.
                    withheld = max(
                        0,
                        _count_attention_summary_items(
                            attention_conn, disclosure_tier=request.disclosure_tier, manifest=manifest
                        ) - len(attention_items),
                    )
                    if attention_items and withheld:
                        ledger.record(
                            _N.STAGE_RETRIEVAL,
                            "windowed",
                            "entity_window_triage_lane",
                            dropped=withheld,
                        )
                    elif not attention_items and withheld:
                        # The window was derived and the triage has nothing in it. That is
                        # a different empty from "this node runs no triage", and only this
                        # line can tell them apart.
                        ledger.empty(
                            _N.CAUSE_NO_MATCH,
                            stage=_N.STAGE_RETRIEVAL,
                            reason="entity_window_no_triage_in_window",
                            dropped=withheld,
                        )
            if manifest.scope_id == "availability:read" and not unproven_closed:
                time_items = _load_time_summary_items(
                    getattr(self._adapters.signal, "_conn", None), query_text)
                if time_items:
                    summaries = time_items + list(summaries)
                    touched.append("signal")
            if manifest.scope_id == "complexity:read" and not unproven_closed:
                complexity_items = _load_complexity_summary_items(
                    getattr(self._adapters.signal, "_conn", None))
                if complexity_items:
                    summaries = complexity_items + list(summaries)
                    touched.append("signal")
            packet["summaries"] = summaries
            counts["summaries"] = len(summaries)
            # Abstention is a complete answer: when a query found nothing, do not
            # dress the empty result with semantic/cluster/graph furniture that
            # reads as confident content about a topic that does not exist.
            abstained = bool(query_text) and not summaries
            if semantic_hits and not abstained:
                packet["semantic_hits"] = semantic_hits
            if ranked_clusters and not abstained:
                packet["topic_clusters"] = ranked_clusters
            # D1.8: do not attach legacy graph_nodes/graph_edges furniture.
            # Product graph answers use entity_edges; dual-graph store is GC-deprecated.
            #
            # A scope's declared `must_not_retrieve` bound one mode out of three.
            # `raw` applied it to its rows and `inference` to the whole packet;
            # summary — the mode most scopes actually answer in — never applied it
            # at all. `availability:read` is the live case: it declares
            # `calendar_events.title`, `conversation_messages.content` and
            # `content`, its ceiling is `inference`, and `summary` outranks that
            # ceiling, so the reachable mode was the unenforced one. Applied to
            # the whole packet, exactly as inference does, so the restriction
            # covers the lanes that grow later as well as the ones here today.
            packet = _strip_forbidden(packet, manifest.must_not_retrieve)
        elif mode == "inference":
            scores: List[Dict[str, Any]] = []
            inference_rare: List[str] = []
            inference_rare_groups: Optional[List[Dict[str, int]]] = None
            if query_text:
                try:
                    inference_rare = _rare_tokens(
                        getattr(self._adapters.signal, "_conn", None),
                        _residual_content_tokens(_query_tokens(needle_text)),
                    )
                    inference_rare_groups = _rare_token_groups(
                        getattr(self._adapters.signal, "_conn", None), needle_groups
                    )
                except Exception:
                    inference_rare = []
                    inference_rare_groups = None
            try:
                from ..config.settings import exposure_profile_visible as _exposure_visible

                _exp_visible = _exposure_visible(getattr(self._adapters.signal, "_conn", None))
            except Exception:
                _exp_visible = True
            # B8: pass plan so first_person / belief filters and owner_authored +
            # speaker_label metadata land on inference scores (summary path already
            # threaded plan; inference previously dropped it → attribution-blind).
            canon_items = _load_canonical_summary_items(
                manifest=manifest,
                adapters=self._adapters,
                query_text=query_text,
                source_ids=source_ids,
                disclosure_tier=request.disclosure_tier,
                rare_query_tokens=inference_rare,
                rare_query_token_groups=inference_rare_groups,
                browse_fallback=True,
                plan=plan,
                conn=getattr(self._adapters.signal, "_conn", None),
                exposure_visible=_exp_visible,
                ledger=ledger,
            )
            for item in canon_items:
                scores.append({k: v for k, v in item.items() if k not in _INFERENCE_CANONICAL_EXCLUDED_KEYS})
            # Packet resolution (owner opt-in, floors already applied by the pipeline):
            # at 'facts'/'facts_all' the inference packet carries fact CONTENT. Facts are
            # DERIVED items — the raw-text exclusions above are about canonical rows and
            # do not apply; what gates here is the owner's setting and the sensitivity
            # class. At 'scores_only' this block is skipped and the packet is
            # byte-compatible with the pre-feature behavior.
            if request.packet_resolution in ("facts", "facts_all"):
                try:
                    from ..features.entities.linking import link_query_entities

                    _fact_conn = getattr(self._adapters.signal, "_conn", None)
                    _linked = link_query_entities(_fact_conn, query_text or "") if _fact_conn else []
                    fact_items = _load_fact_store_items(
                        _fact_conn,
                        query_text or "",
                        _linked,
                        disclosure_tier=request.disclosure_tier,
                        manifest=manifest,
                        temporal_shift=getattr(plan, "temporal_shift", None) if plan else None,
                        as_of=getattr(plan, "as_of", None) if plan else None,
                        include_packet_fields=True,
                        activity_time_range=(plan.time_range if plan and request.owner_mode
                                             and is_dated_activity_query(query_text) else None),
                    )
                    for item in fact_items:
                        if request.packet_resolution != "facts_all" and str(
                            item.get("sensitivity") or ""
                        ) == "special":
                            continue  # special-class needs the explicit facts_all step
                        scores.append(dict(item))
                    if fact_items:
                        touched.append("facts_store")
                except Exception:  # noqa: BLE001 — the facts lane must never break a turn
                    pass
            if unproven_closed:
                pass
            elif manifest.scope_id == "activity:read":
                for item in _load_brief_summary_items(["Profile"]):
                    scores.append({k: v for k, v in item.items() if k not in _INFERENCE_EXCLUDED_KEYS})
            elif manifest.scope_id == "health:read":
                for item in _load_brief_summary_items(["Wellbeing"]):
                    scores.append({k: v for k, v in item.items() if k not in _INFERENCE_EXCLUDED_KEYS})
            elif manifest.scope_id == "schedule:read":
                for item in _load_brief_summary_items(["Time"]):
                    scores.append({k: v for k, v in item.items() if k not in _INFERENCE_EXCLUDED_KEYS})
            elif manifest.scope_id == "availability:read":
                # Minimal disclosure: inference answers with ONE band, not the
                # summary bundle. The band is computed here (store access) and
                # rendered by the game layer; no time items enter the packet.
                band = _availability_band(
                    getattr(self._adapters.signal, "_conn", None), query_text
                )
                if band:
                    packet["availability_band"] = band
            elif manifest.scope_id == "attention:read":
                # Same window as the summary path. An inference packet built from the
                # newest five days while the plan's time range says otherwise is a
                # score for a week the owner did not ask about.
                for item in _load_attention_summary_items(
                        getattr(self._adapters.signal, "_conn", None),
                        window=derived_window,
                        disclosure_tier=request.disclosure_tier, manifest=manifest):
                    scores.append({k: v for k, v in item.items() if k not in _INFERENCE_EXCLUDED_KEYS})
            for dim in manifest.primary_dimensions:
                page = self._adapters.signal.get_by_dimension(dim.lower(), limit=50, offset=0)
                touched.append("signal")
                for item in page.items:
                    if not _fact_disclosure_allowed(item, request.disclosure_tier, manifest):
                        continue
                    scores.append({k: v for k, v in item.items() if k not in _INFERENCE_EXCLUDED_KEYS})
            from .inference import project_semantic_inference_hit, strip_inference_cluster_text

            if ranked_clusters:
                # The black-hole cluster policy has already read `centroid_preview`
                # (`_load_ranked_clusters`) and the exclusion filter below never reads
                # it, so dropping the quote here changes nothing either one decides.
                packet["topic_clusters"] = [
                    strip_inference_cluster_text(cluster) for cluster in ranked_clusters
                ]
                counts["topic_clusters"] = len(ranked_clusters)
            if semantic_hits:
                # Inference exposes only the similarity/id signal from semantic hits, never
                # the record text: not the preview, and not `search_text`, the indexed body.
                packet["semantic_hits"] = [project_semantic_inference_hit(hit) for hit in semantic_hits]
                counts["semantic_hits"] = len(semantic_hits)
            # D1.8: legacy graph_nodes/graph_edges furniture removed (GC-deprecated).
            meta = self._adapters.vector.list_metadata(limit=20, offset=0)
            if meta.total:
                touched.append("vector")
            packet["scores"] = _strip_forbidden(scores, manifest.must_not_retrieve)
            counts["scores"] = len(scores)
            packet = _strip_forbidden(packet, manifest.must_not_retrieve)

        # Activity windows are a response contract across modes. Inference
        # contributors used to bypass summary's strict window and reintroduce
        # all-time relationship/project facts into a weekly recap. Unknown
        # evidence dates cannot prove an event occurred during the window.
        from .planner import is_dated_activity_query
        if mode == "inference" and plan and plan.time_range and request.owner_mode and is_dated_activity_query(query_text):
            for key in ("scores", "semantic_hits"):
                packet[key] = _activity_in_window(packet.get(key) or [], plan.time_range)
                counts[key] = len(packet[key])
            packet.pop("topic_clusters", None)
            packet.pop("availability_band", None)
            packet["time_window"] = {"source": "query_planner", "from": plan.time_range[0], "to": plan.time_range[1]}
            if ledger is not None:
                ledger.record(_N.STAGE_RETRIEVAL, "windowed", "dated_activity_inference")

        retrieval_meta["vector_hits"] = len(semantic_hits)
        retrieval_meta["clusters_returned"] = len(ranked_clusters)

        # THE ROUTINE LANE, AND WHAT IS CARRIED AND WAITING: every item of the packet, whichever
        # lane built it. The exit policy above reads the summaries of a query that has words; the
        # browse summaries, the attention, time and complexity items, the semantic hits, the scores
        # of inference mode and the rows of raw mode never pass it, and until the fourth round the
        # floor at the top of this method kept all of them from a routine once anything was
        # Off-limits. A carried entry no longer closes that floor (`_derived_floor_applies`), so it
        # is applied here, to each item apart: by the ids the item carries and by the share
        # boundary's own matcher (`_carried_items`). Before the exclusions, the thread and the
        # commitment report below, so that each of them is built from what is left and the engine's
        # own model is never handed what was withheld. Lists only: the packet's own fields (its
        # scope, its mode) are the pipeline's words, not the owner's.
        carried = _carried_items(getattr(self._adapters.signal, "_conn", None))
        # BL-112 (2): the entries this request reads, the same way, on every lane the floor at the top used to close.
        for rule in (carried, entries):
            if rule is None:
                continue
            packet = rule.withhold_from(packet, text=False)
            for key in ("summaries", "scores", "rows", "topic_clusters", "semantic_hits"):
                if key in counts and isinstance(packet.get(key), list):
                    counts[key] = len(packet[key])

        # ENFORCED EXCLUSION. "…but nothing from the therapy journal" is compiled to
        # category / tier / entity filters and applied HERE, inside the retrieval
        # boundary — not as a line in the synthesis prompt. A model asked nicely not
        # to mention something has already been shown it; this drops the content
        # before the disclosure filter, the game layer, the stored artifact and the
        # prompt ever see it, on the same plane the tiers and the black-hole policy
        # already run. An exclusion that cannot be compiled is reported as NOT
        # applied rather than passed through as though it had been honoured.
        exclusion_block = _enforce_request_exclusions(
            packet,
            query_text=query_text,
            conn=getattr(self._adapters.signal, "_conn", None),
            ledger=ledger,
        )
        if exclusion_block:
            packet["exclusion"] = exclusion_block
            retrieval_meta.update(_exclusion_meta(exclusion_block))

        # Q7. LAST, deliberately. The thread is a projection of `packet["summaries"]` and
        # is assembled only once nothing further can be removed from them — so the fusion
        # cap, the exit black hole and the exclusions above all subtract from the thread
        # without it having to know they ran. `_strip_forbidden` has already applied the
        # scope's `must_not_retrieve` to the summaries this reads, and the thread carries
        # ids, timestamps and closed-set labels rather than row content, so there is no
        # forbidden column for it to reintroduce.
        _attach_topic_thread(
            packet,
            thread_sink,
            conn=getattr(self._adapters.signal, "_conn", None),
            disclosure_tier=request.disclosure_tier,
            manifest=manifest,
            ledger=ledger,
        )
        if packet.get("topic_thread"):
            retrieval_meta["topic_thread_items"] = len(packet["topic_thread"]["items"])
            retrieval_meta["topic_thread_cross_source"] = bool(
                packet["topic_thread"]["cross_source"]
            )

        # Q1. Beside Q7 and after it, for the same reason and one more. The per-goal
        # report cites record ids as PROOF OF PROGRESS, so every id in it must be an id
        # that survived — the fusion cap, the exit black hole and the exclusions above
        # all have to have finished subtracting before a single citation is written.
        # Draining any earlier would let the mode assert, with an id attached, that the
        # owner did something on evidence the owner's own request removed.
        _attach_commitment_report(
            packet,
            commitment_sink,
            conn=getattr(self._adapters.signal, "_conn", None),
            adapters=self._adapters,
            manifest=manifest,
            disclosure_tier=request.disclosure_tier,
            installed_source_ids=request.installed_source_ids,
            ledger=ledger,
        )
        if packet.get("commitment_report"):
            report = packet["commitment_report"]
            retrieval_meta["commitment_goals"] = int(report.get("goal_count") or 0)
            retrieval_meta["commitment_goals_with_evidence"] = int(
                report.get("goals_with_evidence") or 0
            )

        # Why is this lane empty? Four causes had one message, and two of six
        # sections in a real report chose the wrong one out loud. Anything a stage
        # above already attributed (a gate veto, a denial) wins — this is the
        # fallback for "we looked and there was nothing", which still splits two
        # ways: nothing has ever been stored here, or nothing matched.
        if ledger is not None and _N.result_is_empty(packet):
            if ledger.empty_cause is None:
                stores_empty = _scope_stores_are_empty(
                    getattr(self._adapters.signal, "_conn", None), manifest
                )
                if stores_empty is True:
                    # The remedy differs per case, so the cause carries which one.
                    ledger.empty(
                        _N.CAUSE_STORE_EMPTY,
                        stage=_N.STAGE_RETRIEVAL,
                        reason=_scope_supply_state(
                            getattr(self._adapters.signal, "_conn", None),
                            manifest,
                            request.installed_source_ids,
                        )
                        or "scope_stores_hold_no_rows",
                    )
                else:
                    ledger.empty(
                        _N.CAUSE_NO_MATCH,
                        stage=_N.STAGE_RETRIEVAL,
                        reason="no_row_matched_the_request",
                    )
            retrieval_meta["empty_cause"] = ledger.empty_cause

        self._last_stores = sorted(set(touched))
        return RetrievalBundle(
            context_packet=packet,
            stores_touched=self._last_stores,
            record_counts=counts,
            retrieval_metadata=retrieval_meta,
        )


# Protocol alias for imports
SignalRetrievalAdapter = DefaultSignalRetrievalAdapter
