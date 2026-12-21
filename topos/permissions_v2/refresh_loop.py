"""Node-side refresh of permitted-set search: plan WS7 items RD4/N7 and RD2. Off by default on a node that
is not bound for sharing, on by default once it is (``switches``, decision D5).

Without this, new messages reach a grant only after an owner action. The owner starts
machine assessment over a bounded window, and a grant index is rebuilt only by owner hooks.
The 10 s daemon sweep deletes an index that drifted and never rebuilds it, so the grant
refuses (`search_index_missing`) until the owner acts, and the rolling window slowly empties.
Two parts, each behind its own flag:

``TOPOS_PERMISSIONS_V2_INDEX_RESTORE_ENABLED`` (N7). Restores a grant index that a drift
dropped. MESSAGE_SEARCH.md approved it with four conditions, met here as follows:

1. It runs only to restore an index a drift dropped, never on its own timer. ``observe`` runs
   after each daemon sweep and queues a grant only when an index file that was published has
   gone while the grant is still an active search grant. The last published set is kept on
   disk, so a drop across a restart is still a drop. An index published since the last
   observation counts as published even when it is already gone: the index service reports
   every publish (``SearchIndexService.take_published``), because a sweep that waited on a
   publish's write gate can drop the new index before any observation sees it (2 Oct 2026:
   a restore's own index, and the grant stayed dark 55 minutes). A grant that never had an index is
   never built here; the owner hooks build it. One addition (WS0, 1 Oct): a change of the
   browsing interests a grant signs moves no index basis, so no drift would ever drop that
   index; such a change queues it here too (cause ``interest_changed``, IF-5 I8 below). A
   second (IF-6 §10): a change of the node's facts does not either (cause ``facts_changed``,
   below). A third (IF-5 Lane H1): a change of the journal goal-field rule's state does not
   either (cause ``goal_field_changed``, below). A fourth (NR188, DR-31, behind
   ``TOPOS_PERMISSIONS_V2_INDEX_NARROW_MEMBERS``): an index the sweep narrowed, because new data
   moved some members' context, keeps serving the rest and owes one rebuild for those members
   (cause ``members_narrowed``, ``SearchIndexService.take_narrowed``). The narrowed publish is
   not a publish here: it settles no restore.
2. It re-evaluates the already-signed policy with the unchanged decision function: it calls
   the owner hooks' own ``SearchIndexService.rebuild``, which reads only the ledger's authority.
   First it syncs the node's protection revision the way recipient admission does
   (:func:`protection_sync`), because after a protection clock move every rebuild is otherwise
   `stale`. That changes no policy: an envelope signed before the move still refuses at
   admission (`authority_binding`) until the owner's grant Sync, and the index is ready then.
3. It is coalesced and rate-limited. Drops within ``debounce`` share one pass, passes start at
   least ``min_interval`` apart, and a failed restore backs off exponentially for at most
   ``max_attempts`` tries. After that the grant stays dark until the owner acts, which is the
   behaviour without this module. A running assessment pass defers them. The owner's pass
   defers them up to ``max_defer``. The node's own pass (below) defers them until it ends,
   because each assessment it publishes moves the review digest, so a rebuild started under it
   can only end `stale` and back off: measured, that pushed the restore after a 500-call pass
   back by the backoff, and a run of such passes could spend every attempt. Its end restores at
   once. A node pass that has published nothing for ``max_defer`` (stalled, or only scanning
   current rows) no longer defers them.
4. It builds on a read snapshot outside the write gate (the rebuild's merge-gate path) and
   writes a ``topos-node-system-action/v1`` receipt to the ledger with its cause classes.
   Receipts hold counts, grant ids and policy hashes, never a record, name or reason text.

Many shares on one node (N3). A restore builds one share at a time, most-read first (questions over the days the
ledger keeps, ``PolicyLedger.question_counts``; ties by grant id), so after a protection change drops every index the
shares people use come back first. It builds under ``search_index.BUILD_SLOT``, as the owner-change rebuild queue does
(index_rebuilds.py), so the two never build at once and a later build publishes later. A share that queue has yet to
build is left to it (``owed``), and a restore queued for a drop is settled when that queue publishes the index again
(``_settle_republished``), so one owner change builds its index once. At start, the active search shares with no index
at all go to that queue (``queue_missing_indexes``): their builds were asked for by owner changes a restart cut short,
and condition 1 keeps the restore from ever building them.

``TOPOS_PERMISSIONS_V2_ASSESSMENT_CATCHUP_ENABLED`` (RD2). Keeps the window of every active
p2c-v3 grant assessed as it rolls, for every enabled evidence family. A check runs at most once
per ``catchup_interval`` and starts at most one pass, the first of these that applies:

1. ``startup_backlog``: no full pass has completed here (an install, or a lost state file).
2. ``revision_change``: the rules an assessment is current under (:func:`assessment_revisions`:
   each enabled family's rubric revision, the context versions, the model revision, the journal
   floors, with the interest flag the interest label rubric, and with the derived-facts flag the
   rule that a journal review carries the model's own label (IF-6 v1b)) differ from the ones the last
   completed full pass ran under. An install that changes a rule stales every assessment it
   touches (OD-54 staled every AI-chat assessment, and the grant's AI-chat rows went from 31
   releasable to 0 until a manual pass), so this full pass runs at once, not at night.
3. ``proof_change``: what makes a row provable or eligible moved with no new ingest
   (:func:`proof_digest`: capture receipts, identity attestations, source installs and posture
   overrides, native enrollments, the protection clock, and the NSFW tag sweep's generation, which
   moves when a sweep cleared a flag on an existing row). A capture receipt proves rows ingested
   long ago, an Off-limits edit changes every assessment's context, and a cleared NSFW flag makes a
   row eligible that no assessment has reached; the ingest high-water mark sees none of them. A
   full pass at once.
4. ``budget_continuation``: the last pass stopped at its model budget. The same scope again,
   from the slice it stopped in (below), one ``catchup_interval`` after it ended so that the
   restored index serves in between, until a pass ends within budget. It runs under the rules
   and proof its first pass ran under; a change of either starts a new pass of cause 2 or 3
   instead.
5. ``daily_reconciliation``: the whole window, at least ``full_interval`` apart, and only inside
   ``full_hours``.
6. ``new_ingest``: the conversations (and journal entries) that received rows since the last
   pass, because a new row changes its neighbours' context revision.

The revisions and proof digest the last full pass ran under, and an owed continuation, are kept
in the state file beside the published set, so a restart neither loses them nor re-runs a pass
for a rule that did not change. A pass of cause 2 or 3 does not count as the nightly one. Passes
never rebuild an index themselves: each new assessment moves the review digest, the sweep drops
the index as drift, and the restore above rebuilds it once the pass is idle. Every pass makes at
most ``max_assessed`` model calls (owner decision OD-12 sets the budget).

A pass of either scope covers the whole window of the widest active knowledge grant. The worker
refuses a window wider than 31 days, a guard that stays, so the pass walks it in adjacent slices
of at most 31 days, newest first, one worker run each (:func:`window_slices`). Before this every
pass covered only the newest 31 days: on a 90-day grant, rows 31-90 days old that a capture
receipt proved, a rule change staled or an install brought stayed unassessed (WS0, 1 Oct). The
slices of a pass share its budget. The next slice starts in the tick the previous one ends, so
neither the restore nor the interest refresh sees the pass end between them. The state above
moves only when the last slice ends within budget: a restart mid-pass marks nothing done and the
next check plans again. A pass that stops at its budget in an older slice owes that slice and
every older one as planned (the continuation's ``slices``), and when the last of them ends within
budget the ingest high-water mark becomes the time the window's newest slice was walked
(``high_water``), so ``new_ingest`` re-checks the rows that arrived since. One receipt per pass,
its slices' counts summed, its window the slices it planned.

With ``TOPOS_PERMISSIONS_V2_INTEREST_SOURCES`` also on (IF-5 Q&A I8), the browsing-interest
objects are kept stored and their labels assessed: after a pass, inside what that pass left of
its budget, or once per ``interest_interval`` when nothing else ran. The objects are built on a
read snapshot and stored by ``interest_family.persist`` in one short write under the gate. The
labels with no current assessment (``interest_review.pending``) are assessed one model call at a
time with no lock held, each published by ``interest_review.publish`` under the gate against the
protected vocabulary current at that moment. That is ``interest_review.assess_pending``'s own
sequence, run by its parts because it holds one connection across its model calls, which from a
background thread means taking SQLite's write lock outside the gate. When a run stored, closed or
labelled anything, the grants that sign interests and have an index here are queued for a rebuild
on the restore's own queue (cause ``interest_changed``; its debounce, interval, deferral and
backoff), because a new interest or a newly assessed label moves no index basis, so no drift
would ever drop the index (WS0, 1 Oct, on Lane C's finding). With the flag off nothing here
touches the interest family.

The time of the last interval run is kept in the state file (``last_interest_at``), so a restart
does not make the refresh due at once (4 Nov 2026). Measured on the owner's node: the refresh
nearly always finds a current-month interest whose visits moved, and the full rebuild of every
interest grant it then queues (306 s and 249 s after the 4 Nov restart, each publish holding the
write gate 22-29 s) landed on top of the restart's own graph rebuild. A kept time from the future
(the clock went back) or one older than the interval leaves the refresh due, as before.

A cluster whose own label is a bad name for a grant (it names a site, echoes a page title, or is
not a short topic name) and which nothing explicitly excludes is given a second try at a label in
the same refresh (``interest_relabel``; owner direction, 1 Oct): after the labels owed an
assessment, inside the same budget, at most ``interest_relabel.RETRIES`` model calls per cluster
label in total. Each call runs with no lock held, and each answer is judged and stored in one
short write under the gate, against the rows current at that moment. When a label is accepted the
objects are built and stored again and the new labels assessed, still inside the budget. The
second tries are model calls a dark grant would wait for, so when a restore is owed they wait
once for the next round, which follows that restore. ``TOPOS_PERMISSIONS_V2_INTEREST_RELABEL``
set off turns the second tries off: the refresh is then what it was without them, and its
receipt carries none of their counts.

With ``TOPOS_PERMISSIONS_V2_SELECTIVE_FACTS_ENABLED`` on, or the legacy
``TOPOS_PERMISSIONS_V2_DERIVED_FACTS`` experiment on (IF-6 §10; inert without the journal family), a fact the
extractor writes after a grant's index was built (the derivation pass lags the ingest, or a re-derivation closes
and replaces a fact on an already-indexed entry) moves no index basis and no member row, so no drift would drop
the index and the fact would wait for an unrelated rebuild. ``observe`` therefore keeps a cheap digest of the
facts (:func:`fact_digest`: their count, the highest rowid, the latest ``valid_from`` and ``valid_to``), kept in
the state file so a restart compares with the last one seen; when it moves, the active knowledge grants that could
release a fact (explicit selective consent, or the legacy journal/fact experiment) and have an index here are queued on the
restore's own queue, cause ``facts_changed`` (its debounce, interval, deferral and backoff). A grant whose rebuild
is running when its facts move again stays queued for one more rebuild, so a fact written behind a build's
snapshot is not dropped with the finished entry. With the flag off nothing is read or queued.

With the journal goal field on (IF-5 Lane H1: ``TOPOS_PERMISSIONS_V2_JOURNAL_GOAL_FIELD`` and the journal family),
a journal entry's goal field reaches a grant's index as a stored goal, and every index build stores its own
grant's fields first (``SearchIndexService.rebuild``), so a new journal member's goal joins with the restore that
its new assessment already causes. What no drift shows is the rule itself moving: an install that changes
``journal_goal_field.VERSION``, or its flags coming on or going off. ``observe`` therefore compares the rule's
state (:func:`goal_field_state`) with the one kept in the state file, which is the state the indexes here were last
built under; when they differ, the active grants that can hold such a goal (``permitted_derivation.goal_field_grant``:
a knowledge grant that signs ``journal_entry`` and ``goal`` or ``relationship``) and have an index here are queued
on the restore's own queue, cause ``goal_field_changed`` (its debounce, interval, deferral and backoff), and the new
state is kept only once their restores have run, so a restart in between queues them again. A node that never kept
one compares with "off": the first observation after an upgrade that brings the rule queues them. No owner command
is needed for a goal to join, and none is taken away: the owner's route still runs the same pass.

Both act as the node's own process for its owner, the precedent of
``Runtime.ensure_evidence_reviews``. Nothing here changes what a recipient can receive: a
record still leaves the node only if the per-candidate re-decision permits it at read time.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal, get_args

from pydantic import model_serializer

from ..core import owner_requests
from . import switches
from .canonical import PolicyError
from .contract import Hash, Identifier, Number, StrictModel
from .opaque_ids import private_file
from .search_contract import CAPABILITY_KNOWLEDGE_SEARCH, RELEASABLE_SEARCH_CAPABILITIES

_log = logging.getLogger(__name__)

RESTORE_FLAG = switches.INDEX_RESTORE.name
CATCHUP_FLAG = switches.ASSESSMENT_CATCHUP.name
MIN_INTERVAL_ENV = switches.INDEX_RESTORE_MIN_INTERVAL.name
BUDGET_ENV = switches.ASSESSMENT_CATCHUP_MAX_PER_PASS.name
STATE_FILE = "refresh-state.json"
#: Whether the builds this loop owes are kept in the state file as they are queued, and asked for again at the
#: next start (``RefreshLoop._persist_owed``, ``_restore_owed``). Off by default.
DEBT_ENV = "TOPOS_INDEX_DEBT_DURABLE"
# Unchanged by the keys added after v1 (revisions, proof, continuation, a continuation's slices): each is
# optional, a file without one loads with it empty, and an older loop reading a newer file ignores them.
STATE_VERSION = "topos-search-refresh-state/v1"
RECEIPT_VERSION = "topos-node-system-action/v1"
PROOF_VERSION = "topos-refresh-proof/v1"
FACTS_VERSION = "topos-refresh-facts/v1"
# The assessment worker's own bound on one run (AutomaticReviewWorker._launch refuses a wider window, as it does
# for an owner-started pass; that refusal is a guard and stays). A wider grant window is walked in slices of at
# most this, newest first, one worker run each (window_slices).
MAX_SLICE_SECONDS = 31 * 86400
# A worker run's counts, summed over the slices of one pass into its receipt.
_COUNTS = ("scanned", "assessed", "current", "withheld", "unresolved")
# The worker gives up a pass after this many model failures in a row; the interest labels do too.
MAX_CONSECUTIVE_FAILURES = 3

CauseClass = Literal["review_changed", "protection_changed", "context_changed", "restart_gap", "interest_changed",
                     "facts_changed", "goal_field_changed", "review_added", "members_narrowed"]
# The causes of a restore queued because an index was dropped. A publish of that index since then settles such a restore
# (``observe``): the new file is either current, or stale and dropped again by the next sweep, which queues it anew.
# The other causes ask for a build of an index that is still there, so only a restore can settle them.
# BL-157: `review_added` is the build owed by an index kept serving while the review digest moved (search_index
# `take_refresh_needed`); a publish of that index since settles it like a drop's restore. NR188: so is
# `members_narrowed`, the build owed by an index the sweep narrowed (search_index `take_narrowed`): a build's publish
# brings the withheld members back. The narrowed publish itself is never reported as a publish, so it settles nothing.
DROP_CAUSES = frozenset({"review_changed", "protection_changed", "context_changed", "restart_gap", "review_added",
                         "members_narrowed"})


#: The causes of a build owed by an index that is still serving. BL-157's `review_added`, and `facts_changed`
#: (FT168-D1): a newly written fact, or the owner switching an ontology, asks for a build of an index that is there.
#: NR188's `members_narrowed`: the narrowed index serves the rest, and owes one build for the members it withholds.
REFRESH_CAUSES = frozenset({"review_added", "facts_changed", "members_narrowed"})


#: The causes that say an index was gone when its restore was queued. An entry with only these is settled, with no
#: build, when the index is there again and passes the request path's own basis check (``RefreshLoop._back_and_proven``).
#: Never the builds owed by an index that kept serving: such an index passes that check by definition, and settling
#: it there would lose the build it owes.
GONE_CAUSES = DROP_CAUSES - REFRESH_CAUSES


def _refresh_only(entry: dict) -> bool:
    """A build owed by an index that is still serving, and nothing else: never a restore (R-N153 R1). Such a build
    waits on the refresh's own last run, not the restore's, so it never takes the slot a dropped index needs:
    before FT168-D1 a `facts_changed` build did, and a share dropped within `min_interval` of one stayed dark for
    up to `min_interval` instead of the debounce."""
    return bool(entry["causes"]) and entry["causes"] <= REFRESH_CAUSES
RestoreState = Literal["ready", "over_cap", "removed", "stale", "failed"]
CatchUpCause = Literal["startup_backlog", "daily_reconciliation", "new_ingest", "revision_change", "proof_change",
                       "budget_continuation"]
Scope = Literal["full_window", "changed_conversations"]
# The full passes whose completion counts as the nightly reconciliation. A continuation counts as
# its first pass would; a pass for a rule or proof change does not move the nightly schedule.
RECONCILING = frozenset({"startup_backlog", "daily_reconciliation"})


class RestoredGrant(StrictModel):
    grant_id: Identifier
    policy_hash: Hash | None
    state: RestoreState
    member_count: Number


class RestoreReceipt(StrictModel):
    version: Literal["topos-node-system-action/v1"]
    action: Literal["search_index_restore"]
    actor: Literal["node_system"]
    cause_classes: list[CauseClass]
    first_drop_at: Number
    started_at: Number
    finished_at: Number
    protection_synced: bool        # the sync before the rebuilds moved the node's protection revision
    grants: list[RestoredGrant]


class CatchUpReceipt(StrictModel):
    """One per pass: the counts are its slices' summed, the window spans the slices it planned."""
    version: Literal["topos-node-system-action/v1"]
    action: Literal["message_assessment_catchup"]
    actor: Literal["node_system"]
    cause_class: CatchUpCause
    scope: Scope
    window_after: Number
    window_before: Number
    started_at: Number
    finished_at: Number
    state: Literal["complete", "cancelled", "failed"]
    scanned: Number
    assessed: Number
    current: Number
    withheld: Number
    unresolved: Number
    budget_exhausted: bool


class InterestRefreshReceipt(StrictModel):
    """IF-5 Q&A I8: browsing-interest objects stored and their labels assessed. Counts only, never a label."""
    version: Literal["topos-node-system-action/v1"]
    action: Literal["interest_refresh"]
    actor: Literal["node_system"]
    cause_class: Literal["after_pass", "interval"]
    started_at: Number
    finished_at: Number
    state: Literal["complete", "cancelled", "failed"]
    inserted: Number      # interest_family.persist: objects stored anew
    closed: Number        # ...closed because they changed or no longer qualify
    unchanged: Number
    pending: Number       # labels with no current assessment (interest_review.pending)
    assessed: Number      # labels assessed and published
    unresolved: Number    # model calls that failed, or whose publication the vocabulary refused
    budget: Number        # model calls allowed: what the pass before left, or OD-12's budget
    budget_exhausted: bool
    rebuild_requested: Number   # grants that sign interests queued for a rebuild because interests changed
    # interest_relabel: a second try at a label that is a bad name. None, and absent from the stored receipt, when
    # the refresh ran without it (its switch off) and in every receipt written before it.
    relabel_pending: Number | None = None   # clusters owed a second label when the refresh began
    relabel_calls: Number | None = None     # model calls made for them
    relabelled: Number | None = None        # second labels every label check accepted
    # Of `closed`, the objects stored again with the label, month and band the closed row had: only the counted
    # visits behind the content revision moved (`interest_family.persist`). Such a run still queues the rebuild
    # (the sealed member binds that revision, and a release refuses a member whose object moved), so this count is
    # how a reader tells the hourly churn of the open month from a new, changed or gone interest. Absent from every
    # receipt written before it.
    digest_only: Number | None = None

    @model_serializer(mode="wrap")
    def _without_counts_that_were_not_taken(self, handler):
        data = handler(self)
        if isinstance(data, dict):
            for key in ("relabel_pending", "relabel_calls", "relabelled", "digest_only"):
                if data.get(key) is None:
                    data.pop(key, None)
        return data


@dataclass(frozen=True)
class RefreshSettings:
    restore: bool = False
    catchup: bool = False
    debounce: float = 30.0
    min_interval: float = 300.0       # OD-11: the coalescing interval
    max_defer: float = 600.0
    backoff: float = 300.0
    max_backoff: float = 3600.0
    max_attempts: int = 8
    catchup_interval: float = 300.0
    # With nothing shared yet there is nothing to assess for: how soon the catch-up looks again (run_catchup).
    no_share_recheck: float = 30.0
    full_interval: float = 72000.0   # at least 20 h between full passes...
    # ...and only inside this local-time window, because every new assessment darkens the grant
    # until the restore that follows the pass. None runs one whenever full_interval has passed.
    full_hours: tuple[int, int] | None = (2, 6)
    max_assessed: int = 500           # OD-12: local-model calls per pass
    tick: float = 5.0
    interests: bool = False           # IF-5 I8: TOPOS_PERMISSIONS_V2_INTEREST_SOURCES, with catch-up on
    relabels: bool = False            # interest_relabel: with interests, unless its switch is set off
    interest_interval: float = 3600.0
    facts: bool = False               # IF-6 §10: TOPOS_PERMISSIONS_V2_DERIVED_FACTS (journal family on), restore on
    durable_debt: bool = False        # TOPOS_INDEX_DEBT_DURABLE: owed builds survive a restart (state file `owed`)

    @classmethod
    def from_env(cls, env=None) -> "RefreshSettings":
        """The loop's switches (``switches``): off on a node that is not bound unless set, on a bound one unless set."""
        restore = switches.on(switches.INDEX_RESTORE, env)
        # Catch-up without restore would drop every grant index on its first new assessment and
        # leave it dark, so it only runs with restore on.
        catchup = restore and switches.on(switches.ASSESSMENT_CATCHUP, env)
        interests = relabels = False
        if catchup:
            # The interest index's own reading of its flag, so the two never disagree about it.
            from .interest_index import enabled as interest_sources_enabled
            from .interest_relabel import enabled as relabel_enabled
            interests = interest_sources_enabled(env)
            relabels = interests and relabel_enabled(env)
        facts = False
        if restore:
            # The projection's own reading of its flag (and of the journal family it needs), so they never disagree.
            from .inferred_facts import enabled as derived_facts_enabled
            facts = derived_facts_enabled(env) or switches.on(switches.SELECTIVE_FACTS, env)
        durable = str((os.environ if env is None else env).get(DEBT_ENV, "")).strip().lower() in {"1", "true", "on", "yes"}
        return cls(restore=restore, catchup=catchup,
                   min_interval=float(switches.number(switches.INDEX_RESTORE_MIN_INTERVAL, env)),
                   max_assessed=switches.number(switches.ASSESSMENT_CATCHUP_MAX_PER_PASS, env), interests=interests,
                   relabels=relabels, facts=facts, durable_debt=restore and durable)

    @property
    def enabled(self) -> bool:
        return self.restore or self.catchup


def assessment_revisions(*, interests: bool = False, env=None) -> dict:
    """The rules a machine assessment is current under (``automatic_message_review.is_current``), for the
    families enabled now. Version strings and hashes only. Raises what the pinned rubric's read raises."""
    from .automatic_message_review import (CONTEXT_VERSIONS, JOURNAL_CONTEXT, JOURNAL_FLOORS_VERSION,
                                           JOURNAL_MODEL_LABEL_VERSION, MODEL_REVISION, rubric_revision_for)
    from .inferred_facts import enabled as derived_facts_enabled
    from .evidence_families import enabled_tables
    tables = enabled_tables(env)
    revisions = {"model": MODEL_REVISION, "rubric": {table: rubric_revision_for(table) for table in tables},
                 "context": {table: CONTEXT_VERSIONS[table] for table in tables if table in CONTEXT_VERSIONS}}
    if "journal_entries" in tables:
        revisions["context"]["journal_entries"] = dict(JOURNAL_CONTEXT)
        revisions["journal_floors"] = JOURNAL_FLOORS_VERSION
        if derived_facts_enabled(env):
            # IF-6 v1b: a journal review must carry the model's own protected label (`is_current`); turning the
            # flag on is a rule change, so the catch-up re-assesses the journal reviews published without one.
            revisions["journal_model_label"] = JOURNAL_MODEL_LABEL_VERSION
    if interests:
        from .interest_review import rubric_revision as interest_rubric_revision
        revisions["interest_rubric"] = interest_rubric_revision()
    return revisions


def _columns(conn, table: str) -> set:
    found = conn.execute("SELECT type FROM sqlite_master WHERE name=?", (table,)).fetchmany(2)
    if len(found) != 1 or found[0][0] != "table":
        return set()
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _sha256(value) -> str | None:
    return None if value is None else hashlib.sha256(str(value).encode("utf-8", "surrogatepass")).hexdigest()


# (part, table, columns it needs, query). Ids, counts, states and times only; constant SQL. A table
# that is absent, or lacks a column, contributes nothing (a node without the feature has no such proof).
_PROOF_QUERIES = (
    # OD-50/OD-52 receipts (journal, browser visits, AI-chat export imports) and OD-39's AI-chat capture
    # receipts: append-only, so the listing changes exactly when one is attested or revoked.
    ("capture_receipts", "capture_receipts",
     {"owner_id", "canonical_table", "receipt_id", "row_count", "attested_at", "revoked_at"},
     "SELECT canonical_table, receipt_id, row_count, attested_at, revoked_at FROM capture_receipts "
     "WHERE owner_id=? ORDER BY canonical_table, receipt_id"),
    ("ai_chat_capture_receipts", "ai_chat_capture_receipts",
     {"owner_id", "source_id", "receipt_id", "row_count", "attested_at", "revoked_at"},
     "SELECT source_id, receipt_id, row_count, attested_at, revoked_at FROM ai_chat_capture_receipts "
     "WHERE owner_id=? ORDER BY source_id, receipt_id"),
    # The owner's identity attestations: an append-only ledger keyed by its sequence.
    ("identity_attestations", "permissions_v2_identity_attestations", {"sequence"},
     "SELECT COUNT(*), MAX(sequence) FROM permissions_v2_identity_attestations"),
    # Posture overrides per dataset, which evidence._source_posture reads beside the installs.
    ("posture_overrides", "user_ingestion_sources", {"source_id", "dataset_id", "posture"},
     "SELECT source_id, dataset_id, posture FROM user_ingestion_sources ORDER BY source_id, dataset_id"),
    # Native iMessage enrollments: a recovery adds one, a refresh (RD8) moves its revision.
    ("native_enrollments", "ingest_provenance_enrollments", {"enrollment_id", "revision", "state", "source_generation"},
     "SELECT enrollment_id, revision, state, source_generation FROM ingest_provenance_enrollments "
     "ORDER BY enrollment_id"),
)
# Source clock v2's own list (ingest_provenance._WATCHED_UPDATE_COLUMNS): what an install row's posture rests on,
# never a sync receipt (last_sync_at, updated_at).
_INSTALL_COLUMNS = ("source_id", "install_id", "is_active", "status", "scope_key", "source_definition_json")


def proof_digest(conn, *, owner_id: str) -> str:
    """What makes a row provable or eligible, as one digest. ``conn`` is one read snapshot of the canonical
    database; nothing it reads is a row of evidence, and only the digest leaves here."""
    from .protection_clock import clock_state
    hasher = hashlib.sha256(PROOF_VERSION.encode("ascii"))

    def part(name, value):
        hasher.update(json.dumps([name, value], sort_keys=True, separators=(",", ":"), default=str).encode("utf-8"))

    for name, table, needed, sql in _PROOF_QUERIES:
        if needed <= _columns(conn, table):
            part(name, [list(row) for row in conn.execute(sql, (owner_id,) if "?" in sql else ())])
    installs = _columns(conn, "source_runtime_installs")
    if {"source_id", "is_active", "status"} <= installs:
        present = [column for column in _INSTALL_COLUMNS if column in installs]
        rows = conn.execute(f"SELECT {', '.join(present)} FROM source_runtime_installs").fetchall()
        hashed = [[_sha256(value) if column == "source_definition_json" else value
                   for column, value in zip(present, row)] for row in rows]
        # Every install row, retired ones too: ai_chat_capture.install_dataset reads them all.
        part("source_installs", [present, sorted(hashed, key=lambda row: json.dumps(row, default=str))])
    try:
        # Off-limits, owner-only marks, exclusions, attestations and native publication move it.
        part("protection_clock", list(clock_state(conn)))
    except PolicyError:
        part("protection_clock", None)
    # A finished NSFW tag sweep that cleared a flag on an existing row (disclosure.nsfw_tags): the row is eligible
    # with no assessment and nothing else about it moves, so without this no pass would ever reach it. A node
    # where no sweep has cleared a flag adds nothing, and its digest keeps the bytes it had.
    # DR-81, proof by default: rows already on the node become provable with no receipt, no install and no ingest
    # moving, so without this the rule waits for the next nightly full pass. Added only while it is on: a node with
    # it off keeps the bytes it had.
    from . import source_proof
    if source_proof.enabled():
        part("source_proof_default", source_proof.digest_inputs(conn, owner_id=owner_id))
    from topos.disclosure.nsfw_tags import tag_generation
    generation = tag_generation(conn)
    if generation is not None:
        part("nsfw_tag_generation", generation)
    return hasher.hexdigest()


def fact_digest(conn) -> str:
    """IF-6 §10: the node's facts, as one cheap digest. Their count, the highest rowid, the latest ``valid_from`` and
    the latest ``valid_to``: a new fact and a closed one move it, an edit in place does not (its row digest is the
    index member's own check). Raises what the read raises; the caller then queues nothing.

    The owner's ontology switches move it too (13 Oct 2026). Which facts a share may release also depends on which
    admitted ontologies are switched on at this node (`selective_facts.enabled_ontologies`), and a switch changes no
    fact row. So a switch queues the same build, cause `facts_changed`, and the index that is there keeps serving
    meanwhile: the release decides the switch again on every request, so nothing of an ontology switched off is
    served from it, and what one switched on adds arrives with the build. The state is added only while an admitted
    ontology is off (or the registry cannot be read), so on a node with them all on the digest is the one it kept
    before this rule and an upgrade queues nothing."""
    from .selective_facts import enabled_revision
    from .expanded_facts import SEMANTICS
    row = conn.execute("SELECT COUNT(*), MAX(rowid), MAX(valid_from), MAX(valid_to) FROM signal_objects "
                       "WHERE object_type='fact'").fetchone()
    on = enabled_revision(conn)
    switched = [] if on == sorted(SEMANTICS) else [{"ontologies_on": on}]
    return hashlib.sha256(json.dumps([FACTS_VERSION, list(row), *switched], default=str).encode("utf-8")).hexdigest()


def goal_field_state(env=None) -> str | None:
    """IF-5 Lane H1: the journal goal-field rule as an index build applies it. Its version while its flag and the
    journal family are on (`SearchIndexService._store_goal_fields` reads the same two), None while either is off."""
    from . import journal_goal_field
    from .evidence_families import family
    if not journal_goal_field.enabled(env) or not family("journal_entries").enabled(env):
        return None
    return journal_goal_field.VERSION


def protection_sync(protocol) -> Callable[[], bool]:
    """Recipient admission's own protection bookkeeping (``NodePolicyProtocol.admit``), run before a restore.

    A protection clock move (Off-limits, owner-only marks, exclusions, an identity attestation, a native
    publication) leaves the ledger's revision behind, and a rebuild against it is always `stale`. The sync is
    the one a recipient's next request would make anyway. True when it moved the revision.
    """
    def sync() -> bool:
        with protocol.ledger._transaction() as db:
            before = protocol.ledger._node(db)["protection_revision"]
            protocol._sync_protection(db)
            return protocol.ledger._node(db)["protection_revision"] != before
    return sync


@contextmanager
def node_principal(owner_id: str):
    """The node's own process acting for its owner on its own socket (see ensure_evidence_reviews)."""
    from topos.principal import OWNER_APP, Principal, reset_principal, set_principal
    token = set_principal(Principal(cls=OWNER_APP, channel="uds", acting_user=owner_id))
    try:
        yield
    finally:
        reset_principal(token)


def window_slices(after: int, before: int) -> list[list[int]]:
    """[after, before] as adjacent slices of at most MAX_SLICE_SECONDS, newest first: one worker run each. The
    worker reads a window closed at both ends, so a row on a shared bound is read by both slices (current the
    second time, no model call) and none falls between them."""
    slices, end = [], before
    while end > after:
        start = max(end - MAX_SLICE_SECONDS, after)
        slices.append([start, end])
        end = start
    return slices


def _valid_resume(slices, high_water) -> bool:
    """A continuation's slices. None walks the whole window again: a file written before slices, or a pass that
    stopped in the window's newest slice. Otherwise the slices still owed, adjacent and newest first, each one the
    worker takes, none newer than the high-water mark the chain leaves."""
    if slices is None:
        return high_water is None
    if type(high_water) is not int or not isinstance(slices, list) or not slices:
        return False
    bound = high_water
    for n, pair in enumerate(slices):
        if not (isinstance(pair, list) and len(pair) == 2 and all(type(value) is int for value in pair)):
            return False
        after, before = pair
        if not 0 <= after < before <= bound or before - after > MAX_SLICE_SECONDS or (n and before != bound):
            return False
        bound = after
    return True


class RefreshLoop:
    """One per runtime. `observe` is called by the daemon sweep; the rest runs on its own thread."""

    def __init__(self, *, ledger, root: Path, index: Callable[[], object], worker: Callable[[], object] | None,
                 settings: RefreshSettings, clock: Callable[[], float] = time.time,
                 sync_protection: Callable[[], bool] | None = None, owed: Callable[[], frozenset] | None = None):
        self.ledger = ledger
        self.root = Path(root)
        self._index, self._worker = index, worker
        self._sync_protection = sync_protection   # protection_sync(protocol) on a node; condition 2
        # N3: the grants the owner-change queue (index_rebuilds.py) has yet to build. A restore leaves them to it, so
        # one owner change builds its index once; a build of theirs that fails leaves the restore to run after.
        self._owed = owed
        self._worker_cache = None
        self.settings = settings
        self.clock = clock
        self.owner_id = ledger.identity.owner_id
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._names: set[str] | None = None       # index files seen at the last observation
        self._signals: tuple | None = None        # (review digest, protection clock) when last settled
        self._pending: dict[str, dict] = {}       # grant id -> causes, attempts, not_before, first_drop_at
        # BL-157: index file -> the review digest whose `review_added` builds used up max_attempts. The same target is
        # not queued again until another digest or a publish of that index (memory only: a restart tries once more).
        self._refresh_exhausted: dict[str, str] = {}
        self._last_restore_at: float | None = None
        # BL-157 (R-N153 R1): the refreshes of indexes that are still serving (`review_added` alone) have their own
        # rate limit and never count as a restore, so a drop right after one is restored after the debounce.
        self._last_refresh_at: float | None = None
        self._last_catchup_check: float | None = None
        self._pass: dict | None = None            # the node's running assessment pass
        self._pass_ended = False                  # a pass just finished: its drops are all in
        self._state: dict | None = None
        self._interest_after_pass: tuple | None = None   # (budget the pass left, was it a full pass)
        self._last_interest_at: float | None = None
        self._interest_clock_read = False         # the kept `last_interest_at` is read once, at the first run
        self._relabels_waited = False             # the last refresh held its second tries back for a restore
        self._facts: str | None = None            # IF-6: the fact digest when last observed
        self._goal_field_owed: tuple | None = None   # (rule state,) queued grants are being rebuilt under

    # -- persisted state -----------------------------------------------------

    def _state_path(self) -> Path:
        return self.root / STATE_FILE

    def _load_state(self) -> dict:
        if self._state is None:
            state = {"version": STATE_VERSION, "names": [], "ingest_high_water": None, "last_full_pass_at": None,
                     "assessment_revisions": None, "proof_digest": None, "continuation": None, "fact_digest": None,
                     "goal_field": None, "last_interest_at": None, "owed": None, "interest_run_open": None}
            try:
                loaded = json.loads(self._state_path().read_text("utf-8"))
                if isinstance(loaded, dict) and loaded.get("version") == STATE_VERSION:
                    state.update({key: loaded.get(key) for key in state if key != "version"})
                    if not isinstance(state["names"], list):
                        state["names"] = []
                    if not isinstance(state["assessment_revisions"], dict):
                        state["assessment_revisions"] = None
                    if not isinstance(state["proof_digest"], str):
                        state["proof_digest"] = None
                    if not isinstance(state["fact_digest"], str):
                        state["fact_digest"] = None
                    if not isinstance(state["goal_field"], str):
                        state["goal_field"] = None
                    if type(state["last_interest_at"]) is not int or state["last_interest_at"] < 0:
                        state["last_interest_at"] = None
                    if not self._valid_continuation(state["continuation"]):
                        state["continuation"] = None
                    if not self._valid_owed(state["owed"]):
                        state["owed"] = None
                    if state["interest_run_open"] is not True:
                        state["interest_run_open"] = None
            except (OSError, ValueError):
                pass
            self._state = state
        return self._state

    @staticmethod
    def _valid_continuation(owed) -> bool:
        if not isinstance(owed, dict) or owed.get("origin") not in get_args(CatchUpCause):
            return False
        if not _valid_resume(owed.get("slices"), owed.get("high_water")):
            return False
        after = owed.get("ingested_after")
        if owed.get("scope") == "full_window":
            return after is None
        return owed.get("scope") == "changed_conversations" and type(after) is int and after >= 0

    @staticmethod
    def _valid_owed(owed) -> bool:
        """``owed`` as this loop writes it: share id -> cause words, nothing else."""
        causes = set(get_args(CauseClass))
        return (isinstance(owed, dict) and all(
            isinstance(grant_id, str) and isinstance(words, list) and words
            and all(isinstance(word, str) and word in causes for word in words) for grant_id, words in owed.items()))

    def _save_state(self) -> None:
        path = self._state_path()
        temporary = path.with_name("." + STATE_FILE + "." + os.urandom(6).hex())
        private_file(temporary)
        # With durable debt off the file is exactly what it was before the setting existed: its two keys are left out.
        stored = (self._state if self.settings.durable_debt else
                  {key: value for key, value in self._state.items() if key not in ("owed", "interest_run_open")})
        try:
            temporary.write_text(json.dumps(stored, sort_keys=True), "utf-8")
            os.replace(temporary, path)
            os.chmod(path, 0o600)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    def _persist_names(self, names: set[str]) -> None:
        """Keep on disk every index that is published or still owed a restore.

        A dropped index stays listed until it is restored, its grant stops being an active search
        grant, or its restore gives up. A restart between a drop and its restore then still sees
        the drop (cause `restart_gap`) instead of forgetting a grant that had an index.
        """
        from .search_index import index_path
        owed = {index_path(self.root, grant_id).name for grant_id in self._pending}
        wanted = sorted(set(names) | owed)
        state = self._load_state()
        if wanted != sorted(state["names"]):
            state["names"] = wanted
            self._save_state()

    # -- durable debt (TOPOS_INDEX_DEBT_DURABLE): the builds owed survive a restart ------------------------

    def _persist_owed(self) -> None:
        """Keep the builds this loop owes in the state file, as share id -> cause words. Called with the loop's lock
        held, wherever the queue changes; written only when it changed. Never raises.

        Why: two kinds of owed build lived only in this queue. ``interest_changed`` was asked for after the interest
        objects had been stored, and ``facts_changed`` just before the new fact digest was kept, so a process that
        exited before the build ran found nothing to ask for at its next start: the share went on serving what it
        held, without what was new, until something else rebuilt it. A node that sleeps when idle exits many times a
        day. Share ids are kept beside this file already (``index_rebuilds.OWED_FILE``): no new kind of data at rest.
        """
        if not self.settings.durable_debt:
            return
        owed = {grant_id: sorted(entry["causes"]) for grant_id, entry in sorted(self._pending.items())
                if entry["causes"]}
        state = self._load_state()
        if (state.get("owed") or {}) == owed:
            return
        state["owed"] = owed or None
        try:
            self._save_state()
        except OSError as exc:
            _log.warning("owed index builds not kept (%s)", type(exc).__name__)

    def _restore_owed(self, now: float) -> None:
        """At the first observation after a start: queue again what the last run owed, for every share that is
        still an active search share, with its causes. Tries and back-off start afresh. And if the last run ended
        inside an interest refresh (``interest_run_open``), the shares that sign interests are queued too: that
        run may have stored new interests and never reached the request for their build. Called with the lock held.
        """
        if not self.settings.durable_debt:
            return
        state = self._load_state()
        owed = state.get("owed") or {}
        active = {grant_id for grant_id, _authority, policy in self._active_grants(int(now))
                  if policy.versions.capability in RELEASABLE_SEARCH_CAPABILITIES}
        for grant_id, causes in owed.items():
            if grant_id not in active:
                continue
            entry = self._pending.setdefault(grant_id, {"causes": set(), "attempts": 0, "not_before": 0.0,
                                                        "first_drop_at": now})
            entry["causes"] |= set(causes)
        if state.get("interest_run_open"):
            try:
                self._request_interest_rebuilds(now)
            except Exception as exc:  # noqa: BLE001 -- class name only; the flag stays, the next start asks again
                _log.warning("interest rebuild request at start failed (%s)", type(exc).__name__)
            else:
                # Asked for and kept (the request keeps what it queues): the mark has done its work.
                state["interest_run_open"] = None
                try:
                    self._save_state()
                except OSError as exc:
                    _log.warning("interest refresh mark not cleared (%s)", type(exc).__name__)
        self._persist_owed()
        if self._pending:
            self._wake.set()

    def _mark_interest_run(self, running: bool) -> None:
        """An interest refresh is about to store what it finds (True), or has asked for the builds that follow, or
        found none to ask for (False). Kept in the state file so a process that dies in between asks at its next
        start (``_restore_owed``). Never raises."""
        if not self.settings.durable_debt:
            return
        with self._lock:
            state = self._load_state()
            wanted = True if running else None
            if state.get("interest_run_open") is wanted:
                return
            state["interest_run_open"] = wanted
            try:
                self._save_state()
            except OSError as exc:
                _log.warning("interest refresh mark not kept (%s)", type(exc).__name__)

    # -- N7: restore an index a drift dropped ------------------------------

    def observe(self, service) -> None:
        """After every daemon sweep, with the sweep's own index service. Queues a restore only
        for a published index that has gone; costs a directory listing when nothing moved."""
        if not self.settings.restore:
            return
        try:
            self._observe_facts(service)
        except Exception as exc:  # noqa: BLE001 -- the drop check below still runs; the move is seen next sweep
            _log.warning("fact observation failed (%s)", type(exc).__name__)
        try:
            self._observe_goal_field()
        except Exception as exc:  # noqa: BLE001 -- the drop check below still runs; the move is seen next sweep
            _log.warning("goal field observation failed (%s)", type(exc).__name__)
        # Every index published since the last observation counts as seen, before the listing: one published and
        # dropped in between (the sweep waiting on a publish's gate finds it stale at once) is a drop all the same.
        take = getattr(service, "take_published", None)
        published = set(take()) if callable(take) else set()
        names = {path.name for path in self.root.glob("grant-*.db")}
        with self._lock:
            state = self._load_state()
            restart = self._names is None
            if restart:
                self._restore_owed(self.clock())     # durable debt: what the last run owed, asked for again
            seen = set(state["names"]) if restart else self._names
            previous = seen | published
            self._names = names
            gone = previous - names
            if not gone:
                if restart or names - seen:
                    self._signals = self._current_signals(service)
                self._settle_republished(published & names)
                self._observe_refresh(service, names)
                self._observe_narrowed(service, names, restart)
                self._persist_names(names)
                self._persist_owed()
                return
            causes = self._causes(service, restart)
            now = self.clock()
            for grant_id in self._dropped_grants(int(now), gone):
                entry = self._pending.setdefault(grant_id, {"causes": set(), "attempts": 0, "not_before": 0.0,
                                                            "first_drop_at": now})
                entry["causes"] |= causes
            self._settle_republished(published & names)
            self._observe_refresh(service, names)
            self._observe_narrowed(service, names, restart)
            self._persist_names(names)
            self._persist_owed()
        self._wake.set()

    def _observe_refresh(self, service, names: set[str]) -> None:
        """BL-157: an index the sweep kept serving although the review digest moved owes a build (`review_added`),
        so what is newly shareable reaches it; it serves what it holds meanwhile. Called with the loop's lock held.
        The same target observed again changes nothing (debounce and backoff are kept); a new target while its build
        runs owes one more build."""
        # Order (pinned): after `_settle_republished`. A publish since the last observation settles the entry of an
        # earlier verdict (the owner queue built the index again); a verdict the sweep made on the file now there
        # (its file identity is checked by `take_refresh_needed`) is owed all the same and must survive that settle.
        take = getattr(service, "take_refresh_needed", None)
        dirty = take() if callable(take) else {}
        dirty = {name: revision for name, revision in dirty.items() if name in names}
        if not dirty:
            return
        from .search_index import index_path
        now = self.clock()
        for grant_id in self._dropped_grants(int(now), set(dirty)):
            name = index_path(self.root, grant_id).name
            target = dirty[name]
            if self._refresh_exhausted.get(name) == target:
                continue
            entry = self._pending.setdefault(grant_id, {"causes": set(), "attempts": 0, "not_before": 0.0,
                                                        "first_drop_at": now})
            if entry.get("review_target") == target:
                continue
            entry["review_target"] = target
            entry["causes"].add("review_added")
            if entry.get("running"):
                entry["again"] = True
                entry.setdefault("again_causes", set()).add("review_added")
        self._wake.set()

    def _observe_narrowed(self, service, names: set[str], restart: bool = False) -> None:
        """NR188: an index the sweep narrowed (members moved by new data withheld, the rest serving) owes one build,
        cause `members_narrowed`, which brings the withheld members back with their new context once they are
        assessed again: DR-31's delay for additions. Called with the loop's lock held, after `_settle_republished`,
        as `_observe_refresh` is: the verdict is about the file there now (`take_narrowed` checks its identity).
        Review #3: at the first observation after a start, every index that is still a narrowed copy on disk
        (`narrowed_files`) owes it too, so a restart between the narrowed publish and its build loses nothing."""
        take = getattr(service, "take_narrowed", None)
        owed = set(take()) if callable(take) else set()
        listing = getattr(service, "narrowed_files", None)
        if restart and callable(listing):
            owed |= set(listing())
        owed &= names
        if not owed:
            return
        now = self.clock()
        for grant_id in self._dropped_grants(int(now), owed):
            entry = self._pending.setdefault(grant_id, {"causes": set(), "attempts": 0, "not_before": 0.0,
                                                        "first_drop_at": now})
            entry["causes"].add("members_narrowed")
            if entry.get("running"):
                entry["again"] = True
                entry.setdefault("again_causes", set()).add("members_narrowed")
        self._wake.set()

    def _settle_republished(self, republished: set[str]) -> None:
        """N3: a restore queued for a drop is settled when the index was published again since and is still there.

        The owner-change queue (index_rebuilds.py) publishes an index right after a change; a sweep in between can
        drop the old one first, and the restore it queues would then build the same index once more. A publish passed
        the build's own checks of the clock, the floor and the review digest at its end; anything it missed (a row
        edited during the build) makes the next sweep drop it again, which queues a restore anew. Called with the
        loop's lock held."""
        from .search_index import index_path
        if not republished:
            return
        for name in republished:
            self._refresh_exhausted.pop(name, None)
        for grant_id, entry in list(self._pending.items()):
            if (not entry.get("running") and entry["causes"] <= DROP_CAUSES
                    and index_path(self.root, grant_id).name in republished):
                self._pending.pop(grant_id, None)

    def after_sweep(self, service) -> None:
        """The sweeper's hook. Never raises: an exception here would end the sweep thread."""
        try:
            self.observe(service)
        except Exception as exc:  # noqa: BLE001 -- class name only
            _log.warning("search refresh observation failed (%s)", type(exc).__name__)

    def _current_signals(self, service) -> tuple | None:
        from .protection_clock import clock_state
        try:
            conn = sqlite3.connect(Path(service.resolver.path).as_uri() + "?mode=ro", uri=True)
            try:
                conn.execute("BEGIN")
                clock = tuple(clock_state(conn))
            finally:
                conn.close()
            return service.reviews.current_authority_digest(), clock
        except Exception:  # noqa: BLE001 -- a cause class is diagnosis only
            return None

    # -- IF-6 §10: facts the extractor wrote after a build -----------------

    def _observe_facts(self, service) -> None:
        """Queue the grants that could release a fact when the facts moved since the last observation
        (the last one recorded in the state file across a restart). The first observation only records."""
        if not self.settings.facts:
            return
        digest = self._fact_digest(service)
        if digest is None:
            return
        with self._lock:
            before = self._facts if self._facts is not None else self._load_state().get("fact_digest")
        if before is not None and before != digest:
            self._request_fact_rebuilds(self.clock())   # if this raises, the next sweep sees the same move
        with self._lock:
            self._facts = digest
            state = self._load_state()
            if state.get("fact_digest") != digest:
                state["fact_digest"] = digest
                self._save_state()

    @staticmethod
    def _fact_digest(service) -> str | None:
        try:
            conn = sqlite3.connect(Path(service.resolver.path).as_uri() + "?mode=ro", uri=True)
            try:
                conn.execute("BEGIN")
                return fact_digest(conn)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 -- no digest, no trigger
            _log.warning("fact state unreadable (%s)", type(exc).__name__)
            return None

    def _fact_grants(self, now: int) -> list[str]:
        """Active knowledge grants with selective fact consent or the legacy journal/fact experiment and have an index here, published or owed. A grant that never had an index is still never built
        here: the owner hooks build it."""
        from .search_index import index_path
        names = {path.name for path in self.root.glob("grant-*.db")}
        with self._lock:
            owed = set(self._pending)
        return [grant_id for grant_id, _authority, policy in self._active_grants(now)
                if policy.versions.capability == CAPABILITY_KNOWLEDGE_SEARCH
                and "fact" in policy.search.result_types
                and ({"journal_entry", "fact"} <= set(policy.search.result_types)
                     or getattr(policy.search, "selective_facts", None) is not None)
                and (index_path(self.root, grant_id).name in names or grant_id in owed)]

    def _request_fact_rebuilds(self, now: float) -> int:
        """Queue them on the restore's own queue, cause `facts_changed`. A grant whose rebuild is running now is
        kept for one more rebuild: that build's snapshot may predate the facts that moved."""
        grants = self._fact_grants(int(now))
        with self._lock:
            for grant_id in grants:
                entry = self._pending.setdefault(grant_id, {"causes": set(), "attempts": 0, "not_before": 0.0,
                                                            "first_drop_at": now})
                entry["causes"].add("facts_changed")
                if entry.get("running"):
                    entry["again"] = True
                    entry.setdefault("again_causes", set()).add("facts_changed")
            self._persist_owed()   # before the caller keeps the new fact digest, which would hide the move
        if grants:
            self._wake.set()
        return len(grants)

    # -- IF-5 Lane H1: the goal-field rule's state moved ---------------------

    def _observe_goal_field(self) -> None:
        """Queue the grants that can hold a journal goal field when the rule's state is not the one the state file
        keeps, i.e. the one the indexes here were last built under. Flags and version are fixed for a process, so
        after the first observation this costs one comparison."""
        current = goal_field_state()
        with self._lock:
            if self._goal_field_owed is not None or self._load_state().get("goal_field") == current:
                return
        queued = self._request_goal_field_rebuilds(self.clock())   # if this raises, the next sweep compares again
        with self._lock:
            if queued:
                self._goal_field_owed = (current,)                 # kept once their restores have run
            else:
                self._keep_goal_field(current)                     # no index here to rebuild: nothing is owed

    def _keep_goal_field(self, value) -> None:
        state = self._load_state()
        if state.get("goal_field") != value:
            state["goal_field"] = value
            self._save_state()

    def _goal_field_grants(self, now: int) -> list[str]:
        """Active grants that can hold a journal goal field (``permitted_derivation.goal_field_grant``) and have an
        index here, published or owed. A grant that never had an index is still never built here: the owner hooks
        build it, and that build stores its goal fields like every build."""
        from .permitted_derivation import goal_field_grant
        from .search_index import index_path
        names = {path.name for path in self.root.glob("grant-*.db")}
        with self._lock:
            owed = set(self._pending)
        return [grant_id for grant_id, _authority, policy in self._active_grants(now)
                if goal_field_grant(policy) and (index_path(self.root, grant_id).name in names or grant_id in owed)]

    def _request_goal_field_rebuilds(self, now: float) -> int:
        """Queue them on the restore's own queue, cause `goal_field_changed`."""
        grants = self._goal_field_grants(int(now))
        with self._lock:
            for grant_id in grants:
                entry = self._pending.setdefault(grant_id, {"causes": set(), "attempts": 0, "not_before": 0.0,
                                                            "first_drop_at": now})
                entry["causes"].add("goal_field_changed")
            self._persist_owed()
        if grants:
            self._wake.set()
        return len(grants)

    def _causes(self, service, restart: bool) -> set[str]:
        if restart:
            return {"restart_gap"}
        now, before = self._current_signals(service), self._signals
        if now is None or before is None:
            return {"context_changed"}
        causes = set()
        if now[0] != before[0]:
            causes.add("review_changed")
        if now[1] != before[1]:
            causes.add("protection_changed")
        return causes or {"context_changed"}

    def _active_grants(self, now: int):
        """(grant id, authority, policy) for every grant the ledger holds active right now."""
        found = []
        with self.ledger._transaction() as db:
            for row in db.execute("SELECT grant_id FROM p2a_grants ORDER BY grant_id").fetchall():
                try:
                    authority, policy = self.ledger._authority(db, row["grant_id"], now)
                except PolicyError:
                    continue
                found.append((row["grant_id"], authority, policy))
        return found

    def _dropped_grants(self, now: int, names: set[str]) -> list[str]:
        from .search_index import index_path
        return [grant_id for grant_id, _authority, policy in self._active_grants(now)
                if policy.versions.capability in RELEASABLE_SEARCH_CAPABILITIES and index_path(self.root, grant_id).name in names]

    def _policy_hash(self, grant_id: str, now: int) -> str | None:
        try:
            with self.ledger._transaction() as db:
                authority, _ = self.ledger._authority(db, grant_id, now)
            return authority.policy_hash
        except PolicyError:
            return None

    def _owed_now(self) -> frozenset:
        """The grants the owner-change queue has yet to build; empty when there is none or it cannot say."""
        if self._owed is None:
            return frozenset()
        try:
            return frozenset(self._owed())
        except Exception as exc:  # noqa: BLE001 -- class name only; the restore then runs as before
            _log.warning("owner-change rebuild queue unreadable (%s)", type(exc).__name__)
            return frozenset()

    def _question_counts(self) -> dict:
        """Questions per grant over the days the ledger keeps; empty (grant id order) when unreadable."""
        try:
            return self.ledger.question_counts(now=int(self.clock()))
        except Exception as exc:  # noqa: BLE001 -- class name only; the order is then by grant id, as before
            _log.warning("question counts unreadable (%s)", type(exc).__name__)
            return {}

    def _deferred(self, now: float, first: float) -> bool:
        """Whether a running assessment pass holds the restore back (condition 3)."""
        if self._pass is not None:
            # The node's own pass: a rebuild under it ends `stale` at its next assessment. Its end
            # restores at once; only a pass that has published nothing for max_defer is restored under.
            return now < self._pass["progress_at"] + self.settings.max_defer
        return self._assessing() and now < first + self.settings.max_defer

    def run_pending(self) -> RestoreReceipt | None:
        if not self.settings.restore:
            return None
        now = self.clock()
        with self._lock:
            if not self._pending:
                return None
            first = min(entry["first_drop_at"] for entry in self._pending.values())
            if now < first + self.settings.debounce and not self._pass_ended:
                return None
            if self._deferred(now, first):
                return None
            owed = self._owed_now()
            # OD-11's coalescing interval, per class: a restore (an index that is gone) and a refresh (`REFRESH_CAUSES`
            # alone: an index still serving that owes a build) each wait on their own last run, so a run of
            # refreshes never holds a drop's restore back for min_interval (R-N153 R1, FT168-D1).
            restore_open = self._last_restore_at is None or now >= self._last_restore_at + self.settings.min_interval
            refresh_open = self._last_refresh_at is None or now >= self._last_refresh_at + self.settings.min_interval
            due = {grant_id: entry for grant_id, entry in self._pending.items()
                   if entry["not_before"] <= now and grant_id not in owed
                   and (refresh_open if _refresh_only(entry) else restore_open)}
            if not due:
                return None
            gone = [grant_id for grant_id, entry in due.items() if entry["causes"] and entry["causes"] <= GONE_CAUSES]
        # Outside the loop's lock (the check reads the canonical database and may enter the write gate): a restore
        # queued because an index was gone builds nothing when the index is there again and proven, see
        # ``_back_and_proven``. Before the rate-limit stamps below, so a pass that built nothing delays no restore.
        back = {grant_id: state for grant_id in gone if (state := self._back_and_proven(grant_id)) is not None}
        with self._lock:
            for grant_id, state in back.items():
                from .search_index import _file_state, index_path
                entry = due[grant_id]
                # Settled only while all three still hold, read again under this lock, because the check ran
                # outside it:
                # - it is the same entry;
                # - its causes still all say "the index was gone". The sweep's observation and the interest, fact
                #   and goal-field requests add their cause to this SAME entry (`setdefault`, then `add`). One
                #   added while the check ran is a build an index that serves now owes, and no check of the file
                #   can settle that: popped with the rest it would be lost, and with durable debt on the loss would
                #   be written to disk on the next line. Such an entry stays due and is built, which pays both;
                # - the file is still the one the check proved: one dropped since is a drop to restore.
                if (self._pending.get(grant_id) is entry and entry["causes"] and entry["causes"] <= GONE_CAUSES
                        and _file_state(index_path(self.root, grant_id)) == state):
                    self._pending.pop(grant_id, None)
                    del due[grant_id]
            self._persist_owed()
            if not due:
                return None
            if any(not _refresh_only(entry) for entry in due.values()):
                self._last_restore_at = now
            if any(_refresh_only(entry) for entry in due.values()):
                self._last_refresh_at = now
            self._pass_ended = False
        # NR179 G1 (`ANSWER_HOLDS_BACKGROUND`, off by default): while a share's answer job runs, the pass waits for it
        # (at most 110 s) before its protection sync, and each build again before it starts (below), never while
        # holding the slot. A pass with only ended shares to remove does not wait.
        from . import answer_gate
        answer_gate.hold_background_start(
            only_if=lambda: any(self._policy_hash(grant_id, int(self.clock())) is not None for grant_id in due))
        service = self._index()
        synced = False
        if self._sync_protection is not None:
            try:
                synced = bool(self._sync_protection())
            except Exception as exc:  # noqa: BLE001 -- the rebuild then reports `stale`; class name only
                _log.warning("protection sync before restore failed (%s)", type(exc).__name__)
        from .index_rebuilds import most_read_first
        from .search_index import BUILD_SLOT, index_path
        grants, causes, published = [], set(), set()
        # N3: one share at a time, most-read first (questions over the days the ledger keeps, ties by grant id), so
        # after a protection change drops every index the shares people use come back first.
        for grant_id in most_read_first(due, self._question_counts()):
            entry = due[grant_id]
            answer_gate.hold_background_start(
                only_if=lambda: self._policy_hash(grant_id, int(self.clock())) is not None)
            owner_requests.pace()   # between shares: an owner frame in hand goes first (core/owner_requests.py)
            with self._lock:
                causes |= entry["causes"]
                entry["running"] = True
            policy_hash = self._policy_hash(grant_id, int(self.clock()))
            try:
                # The owner-change queue builds under the same slot: never two builds at once, and a build that
                # starts later publishes later.
                with BUILD_SLOT, node_principal(self.owner_id):
                    result = service.rebuild(grant_id, now=int(self.clock()))
                state, count = result["state"], result["member_count"]
            except Exception as exc:  # noqa: BLE001 -- the rebuild already purged; never log content
                _log.warning("search index restore failed (%s)", type(exc).__name__)
                state, count = "failed", 0
            if state in ("ready", "over_cap"):
                published.add(index_path(self.root, grant_id).name)
            with self._lock:
                entry["running"] = False
                again = entry.pop("again", False)
                if again and state in ("ready", "over_cap"):
                    # IF-6: facts moved while this build ran; its snapshot may predate them. One more, as new.
                    entry.update(causes=entry.pop("again_causes", {"facts_changed"}), attempts=0, not_before=0.0,
                                 first_drop_at=self.clock())
                elif state in ("ready", "over_cap", "removed"):
                    self._pending.pop(grant_id, None)
                else:
                    entry["attempts"] += 1
                    if entry["attempts"] >= self.settings.max_attempts:
                        self._pending.pop(grant_id, None)
                        if "review_target" in entry:
                            self._refresh_exhausted[index_path(self.root, grant_id).name] = entry["review_target"]
                    else:
                        entry["not_before"] = self.clock() + min(
                            self.settings.backoff * 2 ** (entry["attempts"] - 1), self.settings.max_backoff)
                self._persist_owed()   # after each build, so a process killed mid-pass still owes exactly the rest
            grants.append(RestoredGrant(grant_id=grant_id, policy_hash=policy_hash, state=state, member_count=count))
        with self._lock:
            self._signals = self._current_signals(service)
            # What this pass published stays listed even when a sweep has already dropped it, so a restart
            # before the next observation still sees that drop (`restart_gap`).
            self._persist_names({path.name for path in self.root.glob("grant-*.db")} | published)
            if self._goal_field_owed is not None and not any(
                    "goal_field_changed" in entry["causes"] for entry in self._pending.values()):
                # Every grant queued for the rule's new state has had its restore (or its last attempt): keep it.
                self._keep_goal_field(self._goal_field_owed[0])
                self._goal_field_owed = None
        receipt = RestoreReceipt(version=RECEIPT_VERSION, action="search_index_restore", actor="node_system",
                                 cause_classes=sorted(causes), first_drop_at=int(first), started_at=int(now),
                                 finished_at=int(self.clock()), protection_synced=synced, grants=grants)
        self._record(receipt)
        return receipt

    def _back_and_proven(self, grant_id: str) -> tuple | None:
        """Whether a share whose restore was queued for a drop has its index back, and current by the request
        path's own basis check: the identity of the file proven, or None.

        The owner-change queue and the start-up restore publish a share's index too. ``observe`` settles a restore
        when it sees such a publish, but it runs after a sweep, and ``run_pending`` can run first: measured on a
        30 Nov 2026 start, the restore rebuilt, in 88 s, a share the queue had published one second earlier.

        The check is ``SearchIndexService.check_own(members=False)``, exactly as ``restore_at_start`` and a
        recipient's own index load make it: authority, clock, Off-limits closure, review digest, key, integrity.
        A file that fails it is dropped by the check itself, and the restore then builds, as before. Passing it
        decides nothing a recipient receives: a request makes this check and its member checks again for itself
        on its own snapshot, and every record is decided again at release. All that is skipped here is a build,
        so the worst a wrong skip can cost is an index a later sweep drops and queues once more.
        """
        from .search_index import _file_state, index_path
        path = index_path(self.root, grant_id)
        state = _file_state(path)
        if state is None:
            return None
        now = int(self.clock())
        try:
            with self.ledger._transaction() as db:
                authority, _policy = self.ledger._authority(db, grant_id, now)
            self._index().check_own(grant_id, authority, now=now, members=False)
        except PolicyError:
            return None
        except Exception as exc:  # noqa: BLE001 -- class name only; unproven: the restore builds
            _log.warning("restore's index check unavailable (%s)", type(exc).__name__)
            return None
        return state if _file_state(path) == state else None

    # -- RD2: keep the window assessed -------------------------------------

    def _full_pass_due(self, now: int, last_full) -> bool:
        if last_full is None:
            return True  # the backlog after install or a lost state file: run it now
        if now - last_full < self.settings.full_interval:
            return False
        if self.settings.full_hours is None:
            return True
        start, end = self.settings.full_hours
        return start <= time.localtime(now).tm_hour < end

    def _worker_object(self):
        # The runtime's worker is a singleton; resolving it takes the write gate, so do it once.
        if self._worker_cache is None:
            self._worker_cache = self._worker()
        return self._worker_cache

    def _assessing(self) -> bool:
        if self._worker is None:
            return False
        try:
            return self._worker_object().running()
        except PolicyError:
            return False

    def _window_seconds(self, now: int) -> int | None:
        """The widest window of the active knowledge grants, whole: a pass walks it in slices (window_slices)."""
        windows = [policy.search.window.max_age_seconds for _grant, _authority, policy in self._active_grants(now)
                   if policy.versions.capability == CAPABILITY_KNOWLEDGE_SEARCH]
        return max(windows) if windows else None

    @staticmethod
    def _new_ingest(path, high_water: int) -> bool:
        conn = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)
        try:
            from .evidence_families import enabled_tables
            for table in enabled_tables():
                columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                if "ingested_at" not in columns:
                    continue
                if conn.execute(f"SELECT 1 FROM {table} WHERE julianday(ingested_at)>julianday(?,'unixepoch') LIMIT 1",
                                (high_water,)).fetchone():
                    return True
            return False
        finally:
            conn.close()

    def _assessment_revisions(self) -> dict | None:
        """None when the rules cannot be read (the pinned rubric is missing or not the reviewed bytes):
        no change can be told then, and the pass it would start could not assess anyway."""
        try:
            return assessment_revisions(interests=self.settings.interests)
        except Exception as exc:  # noqa: BLE001 -- class name only
            _log.warning("assessment revisions unreadable (%s)", type(exc).__name__)
            return None

    def _proof_digest(self, path) -> str | None:
        """One read-only snapshot of the canonical database, at most once per check; None when unreadable."""
        try:
            conn = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)
            try:
                conn.execute("BEGIN")
                return proof_digest(conn, owner_id=self.owner_id)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 -- no digest, no trigger
            _log.warning("proof state unreadable (%s)", type(exc).__name__)
            return None

    def _plan(self, now: int, state: dict, canonical) -> dict | None:
        """The pass this check starts, or None: the first cause in the module docstring's order that applies.
        Its ``slices`` are None to walk the whole window from the newest slice, or the slices a continuation owes."""
        revisions, proof = self._assessment_revisions(), self._proof_digest(canonical)
        last_full, high_water, owed = state["last_full_pass_at"], state["ingest_high_water"], state.get("continuation")
        # An owed continuation runs under the rules and proof its first pass ran under; a change of either
        # is a new pass of its own cause, compared with those, not with the last completed full pass.
        base = owed if owed is not None else {"revisions": state.get("assessment_revisions"),
                                              "proof": state.get("proof_digest")}
        under = {"revisions": revisions, "proof": proof}

        def full(cause, origin=None, resume=None):
            return {"cause": cause, "origin": origin or cause, "scope": "full_window", "ingested_after": None,
                    "slices": resume.get("slices") if resume else None,
                    "high_water": resume.get("high_water") if resume else None, **under}

        if last_full is None:
            # Nothing to compare with yet: the backlog (or what its budget left of it) establishes the record. What
            # it left resumes at the slice it stopped in only under the rules and proof it ran under; otherwise the
            # whole window again, as before slices.
            same = (owed is not None and owed.get("scope") == "full_window"
                    and owed.get("revisions") == revisions and owed.get("proof") == proof)
            return full("budget_continuation" if owed is not None else "startup_backlog", "startup_backlog",
                        owed if same else None)
        if revisions is not None and revisions != base.get("revisions"):
            return full("revision_change")
        if proof is not None and proof != base.get("proof"):
            return full("proof_change")
        if owed is not None:
            return {"cause": "budget_continuation", "origin": owed["origin"], "scope": owed["scope"],
                    "ingested_after": owed.get("ingested_after"), "slices": owed.get("slices"),
                    "high_water": owed.get("high_water"), **under}
        if high_water is None or self._full_pass_due(now, last_full):
            return full("daily_reconciliation")
        if not self._new_ingest(canonical, high_water):
            return None
        return {"cause": "new_ingest", "origin": "new_ingest", "scope": "changed_conversations",
                "ingested_after": high_water, "slices": None, "high_water": None, **under}

    def run_catchup(self) -> CatchUpReceipt | None:
        """Every tick. Cheap unless a pass is running or finishing, or `catchup_interval` has passed: the
        ledger, the index service, the rules and the canonical database are read at most once per interval."""
        if not self.settings.catchup or self._worker is None:
            return None
        self._hold_before_a_slice()
        now = int(self.clock())
        with self._lock:
            if self._pass is not None:
                worker = self._worker_object()
                if worker.running():
                    self._note_progress(worker, now)
                    return None
                return self._slice_ended(worker, now)
            if self._last_catchup_check is not None and now < self._last_catchup_check + self.settings.catchup_interval:
                return None
            self._last_catchup_check = now
        worker = self._worker_object()
        if worker.running():
            return None  # the owner's own pass; never interfere with it
        with self._lock:
            state = self._load_state()
            window = self._window_seconds(now)
            if window is None:
                # Nothing is shared yet, so there is nothing to assess for, and this check did no work. It must
                # not use up the interval: a node's first check runs the moment sharing comes on, before its
                # owner has made a share, and the first share then waited a whole `catchup_interval` for the
                # node's first pass (297 s on the test bed, in which a recipient was told five times that the
                # Topos has no answer). Look again after `no_share_recheck` instead. Only the ledger's list of
                # active shares is read in between, never per tick.
                self._last_catchup_check = now - max(self.settings.catchup_interval - self.settings.no_share_recheck, 0)
                return None
            plan = self._plan(now, state, self._index().resolver.path)
            if plan is None:
                return None
            slices = plan["slices"] or window_slices(max(now - window, 0), now)
            if not slices:
                return None
            run = {**plan, "slices": slices, "slice": 0, "after": slices[-1][0], "before": slices[0][1],
                   "started_at": now, "progress_at": now, "counts": dict.fromkeys(_COUNTS, 0)}
            self._start_slice(worker, run, now)
            self._pass = run
            from . import sharing_readiness
            sharing_readiness.backlog_pass(run["origin"] == "startup_backlog")   # OFF2N: counted while it runs
        return None

    def _hold_before_a_slice(self) -> float:
        """Kept questions Wave 2 (OFF2N, scope §6.2 item 4): before a tick that may start a slice of a pass (the
        startup backlog's among them), ``answer_gate.hold_background_start``: it waits while a share answer is in hand
        (``ANSWER_HOLDS_BACKGROUND``) or, under the yield rule, an owner frame is in flight, at most 110 s. Here, never
        under the loop's lock, which the daemon sweep's ``observe`` takes after every sweep. Asked only when a wait
        would follow: whether a running pass's slice has ended, or the next check is due."""
        from . import answer_gate

        def may_start() -> bool:
            if self._pass is not None:
                return not self._worker_object().running()
            checked = self._last_catchup_check
            return checked is None or int(self.clock()) >= checked + self.settings.catchup_interval
        return answer_gate.hold_background_start(only_if=may_start)

    def _start_slice(self, worker, run: dict, now: int) -> None:
        """The pass's current slice as one worker run, with what the pass has left of its budget."""
        from .message_review_contract import AutomaticReviewRequest
        after, before = run["slices"][run["slice"]]
        with node_principal(self.owner_id):
            worker.start_node_pass(AutomaticReviewRequest(after=after, before=before), now=now,
                                   ingested_after=run["ingested_after"],
                                   max_assessed=self.settings.max_assessed - run["counts"]["assessed"])
        # A run's status starts at zero. The pass's progress_at stays: starting a slice publishes nothing.
        run["assessed_seen"] = 0

    def _note_progress(self, worker, now: int) -> None:
        """The node pass published another assessment since the last tick: it still holds the restore back."""
        try:
            with node_principal(self.owner_id):
                assessed = worker.status().assessed
        except Exception:  # noqa: BLE001 -- unknown progress keeps the last known time
            return
        if assessed != self._pass["assessed_seen"]:
            self._pass.update(assessed_seen=assessed, progress_at=now)

    def _slice_ended(self, worker, now: int) -> CatchUpReceipt | None:
        """A slice's worker run ended. The pass ends here at its last slice, at its budget, or at a slice that did
        not complete; otherwise the next slice starts in this same tick, so the restore and the interest refresh
        never see the pass end between its slices and no rebuild runs between them."""
        run, ended = self._pass, self._pass_ended
        self._pass, self._pass_ended = None, True   # over, unless the next slice starts below
        with node_principal(self.owner_id):
            status = worker.status()
        for key in _COUNTS:
            run["counts"][key] += getattr(status, key)
        exhausted = run["counts"]["assessed"] >= self.settings.max_assessed
        state = status.state if status.state in ("complete", "cancelled", "failed") else "failed"
        if state == "complete" and not exhausted and run["slice"] + 1 < len(run["slices"]):
            run["slice"] += 1
            try:
                self._start_slice(worker, run, now)
            except Exception as exc:  # noqa: BLE001 -- class name only; the pass ends failed and marks nothing done
                _log.warning("catch-up slice not started (%s)", type(exc).__name__)
                state = "failed"
            else:
                self._pass, self._pass_ended = run, ended
                return None
        return self._finish_pass(run, state, exhausted, now)

    @staticmethod
    def _resume(run: dict) -> dict:
        """Where the continuation of a pass that stopped at its budget starts. In the window's newest slice: the
        whole window again, planned at its own time, as before slices. In an older one: that slice and every older
        one as planned, and the time the newest was walked, which becomes the ingest high-water mark when the last
        ends within budget (new_ingest then re-checks what arrived since)."""
        if run["slice"] == 0 and run["high_water"] is None:
            return {"slices": None, "high_water": None}
        return {"slices": [list(pair) for pair in run["slices"][run["slice"]:]],
                "high_water": run["started_at"] if run["high_water"] is None else run["high_water"]}

    def _finish_pass(self, run: dict, state: str, exhausted: bool, now: int) -> CatchUpReceipt:
        from . import sharing_readiness
        sharing_readiness.backlog_pass(False)
        counts = run["counts"]
        if state == "complete":
            stored = self._load_state()
            if exhausted:
                # Owed: the same scope again from the slice this pass stopped in, under the same rules and proof,
                # one interval from now so the restore that follows this pass serves in between.
                stored["continuation"] = {key: run[key] for key in
                                          ("scope", "ingested_after", "origin", "revisions", "proof")}
                stored["continuation"].update(self._resume(run))
                self._last_catchup_check = now
            else:
                # Rows ingested after the window's newest slice was walked are picked up by the next pass.
                stored["ingest_high_water"] = run["started_at"] if run["high_water"] is None else run["high_water"]
                stored["continuation"] = None
                if run["scope"] == "full_window":
                    if run["origin"] in RECONCILING:
                        stored["last_full_pass_at"] = run["started_at"]
                    if run["revisions"] is not None:
                        stored["assessment_revisions"] = run["revisions"]
                    if run["proof"] is not None:
                        stored["proof_digest"] = run["proof"]
            self._save_state()
            if self.settings.interests:
                self._interest_after_pass = (max(self.settings.max_assessed - counts["assessed"], 0),
                                             run["scope"] == "full_window" and not exhausted)
        receipt = CatchUpReceipt(version=RECEIPT_VERSION, action="message_assessment_catchup", actor="node_system",
                                 cause_class=run["cause"], scope=run["scope"], window_after=run["after"],
                                 window_before=run["before"], started_at=run["started_at"], finished_at=now,
                                 state=state, budget_exhausted=exhausted, **counts)
        self._record(receipt)
        return receipt

    # -- IF-5 Q&A I8: browsing interests stored and their labels assessed ------

    def run_interests(self) -> InterestRefreshReceipt | None:
        """After a pass, within what it left of its budget, or once per `interest_interval` when nothing else
        ran. Never with the interest flag off, never beside a pass, never while the owner's pass runs."""
        if not (self.settings.catchup and self.settings.interests) or self._worker is None:
            return None
        now = int(self.clock())
        with self._lock:
            if self._pass is not None:
                return None
            after, self._interest_after_pass = self._interest_after_pass, None
            if not self._interest_clock_read:
                # Kept across a restart (module docstring): a refresh within the interval is not due again.
                self._interest_clock_read = True
                kept = self._load_state().get("last_interest_at")
                if self._last_interest_at is None and kept is not None and kept <= now:
                    self._last_interest_at = kept
            interval_due = (self._last_interest_at is None
                            or now >= self._last_interest_at + self.settings.interest_interval)
            if after is not None and (after[1] or interval_due):
                cause, budget = "after_pass", after[0]
            elif after is None and interval_due and self._load_state().get("continuation") is None:
                cause, budget = "interval", self.settings.max_assessed
            else:
                return None
        if self._worker_object().running():
            return None  # the owner's own pass; the interval brings this back once it is done
        self._note_interest_run(now)
        self._mark_interest_run(True)   # durable debt: open until the builds that follow are asked for (below)
        counts = dict(inserted=0, closed=0, unchanged=0, digest_only=0, pending=0, assessed=0, unresolved=0, short=False)
        if self.settings.relabels:
            counts.update(relabel_pending=0, relabel_calls=0, relabelled=0)
        try:
            state = self._refresh_interests(budget, counts)
        except Exception as exc:  # noqa: BLE001 -- class name only; never a label
            _log.warning("interest refresh failed (%s)", type(exc).__name__)
            state = "failed"
        short = counts.pop("short")   # a label or a second try the budget did not reach
        requested = 0
        asked = True
        if counts["assessed"] or counts["inserted"] or counts["closed"]:
            try:
                requested = self._request_interest_rebuilds(self.clock())
            except Exception as exc:  # noqa: BLE001 -- class name only
                _log.warning("interest rebuild request failed (%s)", type(exc).__name__)
                asked = False
        if asked:
            self._mark_interest_run(False)   # asked for (and kept, `_persist_owed`), or nothing to ask for
        receipt = InterestRefreshReceipt(version=RECEIPT_VERSION, action="interest_refresh", actor="node_system",
                                         cause_class=cause, started_at=now, finished_at=int(self.clock()), state=state,
                                         budget=budget, budget_exhausted=short or counts["pending"] > budget,
                                         rebuild_requested=requested, **counts)
        self._record(receipt)
        return receipt

    def _note_interest_run(self, at: int | None) -> None:
        """The last interest refresh, kept across a restart (module docstring); None makes the next one due at once.
        A failed write costs only that: the refresh is due at the next start, as it was before."""
        with self._lock:
            self._last_interest_at = at
            state = self._load_state()
            if state.get("last_interest_at") != at:
                state["last_interest_at"] = at
                try:
                    self._save_state()
                except OSError as exc:
                    _log.warning("interest refresh time not kept (%s)", type(exc).__name__)

    def _interest_grants(self, now: int) -> list[str]:
        """Active grants that sign interests (``interest_index.admits``) and have an index here, published or
        owed. A grant that never had an index is still never built here: the owner hooks build it."""
        from .interest_index import admits
        from .search_index import index_path
        names = {path.name for path in self.root.glob("grant-*.db")}
        with self._lock:
            owed = set(self._pending)
        return [grant_id for grant_id, _authority, policy in self._active_grants(now)
                if admits(policy) and (index_path(self.root, grant_id).name in names or grant_id in owed)]

    def _request_interest_rebuilds(self, now: float) -> int:
        """Queue the grants that sign interests on the restore's own queue, cause `interest_changed`."""
        grants = self._interest_grants(int(now))
        with self._lock:
            for grant_id in grants:
                entry = self._pending.setdefault(grant_id, {"causes": set(), "attempts": 0, "not_before": 0.0,
                                                            "first_drop_at": now})
                entry["causes"].add("interest_changed")
            self._persist_owed()
        if grants:
            self._wake.set()
        return len(grants)

    def _refresh_interests(self, budget: int, counts: dict) -> str:
        from . import interest_family as fam
        from . import interest_relabel as relabel
        service = self._index()
        waited, self._relabels_waited = self._relabels_waited, False
        with node_principal(self.owner_id):
            with service.reviews._db() as db:
                opt_outs = service.reviews._opt_outs_in(db)
            built, pending, owed = self._interest_snapshot(service, opt_outs)

            def store(conn):
                if self.settings.relabels:
                    relabel.prune(conn, owner_id=self.owner_id, built=built)
                return fam.persist(conn, built)

            counts.update(self._canonical_write(service, store))
            counts["pending"] = len(pending)
            spent = {"calls": 0, "failures": 0}
            state = self._assess_interest_labels(service, pending, budget, counts, spent)
            if not self.settings.relabels:
                return state            # the refresh as it was before interest_relabel: nothing more is read or asked
            counts["relabel_pending"] = len(owed)
            if state != "complete" or not owed:
                return state
            with self._lock:
                restore_owed = bool(self._pending)
            if restore_owed and not waited:
                # A restore is owed, and it runs right after this refresh. A grant whose index was dropped is dark
                # until it does, and the second tries are model calls it would wait for: they stand back for the
                # next round, which is due at once. Once only: the round after a wait makes them whatever is owed.
                self._relabels_waited = True
                self._note_interest_run(None)
                return state
            state = self._second_labels(service, owed, opt_outs, budget, counts, spent)
            if state != "complete" or not counts["relabelled"]:
                return state
            # A cluster with a second label is an interest object now: store it and assess its label, as above.
            seen = {prepared["label_revision"] for prepared in pending}
            built, pending, _owed = self._interest_snapshot(service, opt_outs)
            fresh = [prepared for prepared in pending if prepared["label_revision"] not in seen]
            stored = self._canonical_write(service, lambda conn: fam.persist(conn, built))
            # Both stores add up; `unchanged` stays the first store's (what this refresh found and left as it was).
            counts.update(inserted=counts["inserted"] + stored["inserted"], closed=counts["closed"] + stored["closed"],
                          digest_only=counts["digest_only"] + stored["digest_only"], pending=counts["pending"] + len(fresh))
            return self._assess_interest_labels(service, fresh, budget, counts, spent)

    def _interest_snapshot(self, service, opt_outs) -> tuple:
        """One read snapshot outside the gate: the objects, the labels owed an assessment (interest_review.pending)
        and, unless interest_relabel is switched off, the clusters owed a second label (interest_relabel.pending)."""
        from . import interest_family as fam
        from . import interest_relabel as relabel
        from . import interest_review as ir
        from .entity_boundary import EntityBoundary
        with service.resolver._read(gated=False) as (conn, _floor):
            boundary = EntityBoundary(conn)
            built = fam.build(conn, owner_id=self.owner_id, now_us=int(self.clock()) * 1_000_000,
                              boundary=boundary, opt_outs=opt_outs)
            return (built, ir.pending(conn, owner_id=self.owner_id, objects=built.objects, boundary=boundary),
                    relabel.pending(conn, owner_id=self.owner_id, built=built) if self.settings.relabels else [])

    def _assess_interest_labels(self, service, pending: list, budget: int, counts: dict, spent: dict) -> str:
        """One model call per label, with no database or gate held; each published under the gate. `spent` counts
        the refresh's model calls against its budget, and its model failures in a row, across both kinds of call."""
        from . import interest_review as ir
        from .entity_boundary import EntityBoundary
        for prepared in pending:
            if spent["calls"] >= budget:
                counts["short"] = True
                break
            if self._stop.is_set() or self._worker_object().running():
                return "cancelled"
            spent["calls"] += 1
            try:
                labels = asyncio.run(ir.assess(prepared))  # one local call; no database or gate is held
            except Exception:  # noqa: BLE001 -- the model's answer may hold text; count it only
                counts["unresolved"] += 1
                spent["failures"] += 1
                if spent["failures"] >= MAX_CONSECUTIVE_FAILURES:
                    return "failed"
                continue
            spent["failures"] = 0
            try:
                # Against the vocabulary current under the gate: one that moved while the model ran refuses.
                self._canonical_write(service, lambda conn: ir.publish(
                    conn, owner_id=self.owner_id, prepared=prepared, classification=labels,
                    boundary=EntityBoundary(conn)))
            except PolicyError:
                counts["unresolved"] += 1
                continue
            counts["assessed"] += 1
        return "complete"

    def _second_labels(self, service, owed: list, opt_outs, budget: int, counts: dict, spent: dict) -> str:
        """interest_relabel's tries for the clusters owed one: each model call with no database or gate held, each
        answer judged and stored in one write under the gate, against the rows and the exclusions current there.
        A call the model did not complete spends no try; an answer that could not be stored (the cluster's label
        or its exclusions moved meanwhile) is dropped."""
        from . import interest_relabel as relabel
        from .entity_boundary import EntityBoundary
        for prepared in owed:
            while prepared is not None:
                if spent["calls"] >= budget:
                    counts["short"] = True
                    return "complete"
                if self._stop.is_set() or self._worker_object().running():
                    return "cancelled"
                spent["calls"] += 1
                counts["relabel_calls"] += 1
                try:
                    answer = asyncio.run(relabel.ask(prepared))  # one local call; no database or gate is held
                except Exception:  # noqa: BLE001 -- the model's answer may hold text; count it only
                    counts["unresolved"] += 1
                    spent["failures"] += 1
                    if spent["failures"] >= MAX_CONSECUTIVE_FAILURES:
                        return "failed"
                    break
                spent["failures"] = 0
                try:
                    result, broken = self._canonical_write(service, lambda conn: relabel.publish(
                        conn, owner_id=self.owner_id, prepared=prepared, answer=answer,
                        now_us=int(self.clock()) * 1_000_000, boundary=EntityBoundary(conn), opt_outs=opt_outs))
                except PolicyError:
                    counts["unresolved"] += 1
                    break
                counts["relabelled"] += result.label is not None
                prepared = relabel.next_try(prepared, result, answer, broken)
        return "complete"

    @staticmethod
    def _canonical_write(service, operation):
        """One short write transaction on the canonical database, under the node write gate."""
        from topos.storage.db.write_gate import with_db_write
        with with_db_write():
            conn = sqlite3.connect(Path(service.resolver.path).as_uri() + "?mode=rw", uri=True, timeout=5)
            try:
                conn.execute("BEGIN IMMEDIATE")
                result = operation(conn)
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    # -- receipts and the thread -------------------------------------------

    def _record(self, receipt) -> None:
        try:
            with node_principal(self.owner_id):
                self.ledger.record_system_action(receipt.model_dump(), now=int(self.clock()))
        except Exception as exc:  # noqa: BLE001
            _log.warning("node system action receipt not recorded (%s)", type(exc).__name__)

    def step(self) -> None:
        """One scheduling round. Never raises: this runs on a daemon thread. The interests run before the
        restore, so one restore follows a pass and the labels assessed after it."""
        for part in (self.run_catchup, self.run_interests, self.run_pending):
            try:
                part()
            except Exception as exc:  # noqa: BLE001 -- class name only; never content
                _log.warning("search refresh step failed (%s)", type(exc).__name__)

    def start(self, service=None) -> None:
        """`service`: observe the published set now, before the sweeper's first sweep can drop an
        index this loop has never seen (a node without a state file has no other record of it)."""
        if not self.settings.enabled or self._thread is not None:
            return
        if service is not None:
            self.after_sweep(service)

        def loop():
            while not self._stop.is_set():
                self.step()
                self._wake.wait(self.settings.tick)
                self._wake.clear()

        self._thread = threading.Thread(target=loop, name="p2c-search-refresh", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()


#: BL-32: how often, until the loop starts, the start-up restore looks at every share's index again.
STARTUP_TICK = 2.0
_startup_stop = threading.Event()
_startup_lock = threading.Lock()
_startup_generation = 0


def stop_startup() -> None:
    """End a start-up restore that is still watching (tests that start a node in-process; a node never needs it)."""
    global _startup_generation
    with _startup_lock:
        _startup_generation += 1
    _startup_stop.set()


def start_at_startup(*, delay: float = 60.0) -> bool:
    """App startup: bring the loop up with the node when its flags are on. A no-op otherwise.

    The permissions runtime is otherwise created by the first request, so after a restart
    nothing would restore or assess until someone asked. The delay keeps the loop, and its
    model work, out of startup.

    BL-32 (T4 F5): the index restore does not wait for it. Until the loop starts, every
    ``STARTUP_TICK`` seconds from the start, every active search share whose index is missing or
    fails the request path's own basis check is queued for its build at once
    (``restore_at_start``). A node's own start-up work can move what an index is judged by: the
    graph reconcile that runs at every start inserted the owner's self entity the first time it
    ran on the rig, which advances the protection clock that every index basis binds, and every
    share was refused until the loop started a minute later. The restore is the loop's own
    switch (``INDEX_RESTORE_ENABLED``)."""
    global _startup_generation
    settings = RefreshSettings.from_env()
    if not settings.enabled:
        return False
    with _startup_lock:
        _startup_stop.clear()
        generation = _startup_generation

    def watching() -> bool:
        with _startup_lock:
            return generation == _startup_generation

    def run():
        from .. import start_gate
        started = time.monotonic()
        state: dict = {}
        # Serve first (topos/start_gate.py): with the start gate on, the loop starts when the gate lets it go, in
        # place of the fixed delay. The basis checks below are not held back: they are what lets a shared question
        # be answered, and the builds they ask for wait on the gate themselves (index_rebuilds.py).
        gated = start_gate.enabled()
        while settings.restore and watching():
            try:
                from .runtime import get_runtime
                restore_at_start(get_runtime(), state=state)
            except PolicyError as exc:
                _log.debug("start-up index restore waits: %s", exc.code)
            except Exception as exc:  # noqa: BLE001 -- class name only; the loop still starts after the delay
                _log.warning("start-up index restore failed (%s)", type(exc).__name__)
            if gated:
                if start_gate.released("owed_index_builds") or _startup_stop.wait(STARTUP_TICK):
                    break
                continue
            remaining = started + delay - time.monotonic()
            if remaining <= 0 or _startup_stop.wait(min(STARTUP_TICK, remaining)):
                break
        if gated:
            start_gate.wait("owed_index_builds", stop=lambda: _startup_stop.is_set() or not watching())
            if _startup_stop.is_set():
                return
        else:
            remaining = started + delay - time.monotonic()
            if remaining > 0 and _startup_stop.wait(remaining):
                return
        if not watching():
            return
        try:
            from .runtime import get_runtime
            runtime = get_runtime()
            # N3 first, so the loop's first round finds those builds owed and leaves them to the queue.
            queue_missing_indexes(runtime)
            with node_principal(runtime.protocol.ledger.identity.owner_id):
                runtime.refresh_loop()
        except PolicyError as exc:
            _log.warning("search refresh not started: %s", exc.code)
        except Exception as exc:  # noqa: BLE001
            _log.warning("search refresh not started (%s)", type(exc).__name__)

    threading.Thread(target=run, name="p2c-search-refresh-start", daemon=True).start()
    return True


def _change_token(index) -> tuple:
    """What a full check depends on beyond the ledger: the canonical database's and the review store's files. A
    write by any means moves them; an index file built or dropped does not."""
    from .search_index import _file_state
    files = []
    for path in (Path(index.resolver.path), Path(index.reviews.path)):
        files += [_file_state(path), _file_state(Path(str(path) + "-wal"))]
    return tuple(files)


def restore_at_start(runtime, *, state: dict) -> list[str]:
    """BL-32: one round of the start-up restore. Every active search share with no index, or whose index fails the
    request path's own basis check (``SearchIndexService.check_own(members=False)``: authority, clock, Off-limits
    closure, review digest, key, integrity; a stale file is dropped by the check itself), and that the owner-change
    queue does not owe yet, goes to that queue, most-read first. The basis checks run only when the canonical database
    or the review store changed since the last round (``state`` keeps the token); every round looks for missing files.
    Returns the shares asked for. Off with search off."""
    from .index_rebuilds import most_read_first
    from .search_index import SearchVerification, index_path
    if not switches.on(switches.MESSAGE_SEARCH):
        return []
    index = runtime.message_search_index()
    rebuilds = runtime.index_rebuilds()
    ledger = runtime.protocol.ledger
    if not state.get("owed_asked"):
        # BL-148: the builds the last run owed (an owner change it acknowledged and quit before publishing) first,
        # whether or not an older index file is still there.
        state["owed_asked"] = True
        asked_owed = rebuilds.request_owed()
        if asked_owed:
            _log.info("start-up index restore asked again for %d owed share builds", len(asked_owed))
    token = _change_token(index)
    full = token != state.get("token")
    now = int(time.time())
    owed = rebuilds.owed()
    shares, active = [], []
    with ledger._transaction() as db:
        for row in db.execute("SELECT grant_id FROM p2a_grants ORDER BY grant_id").fetchall():
            try:
                authority, policy = ledger._authority(db, row["grant_id"], now)
            except PolicyError:
                continue
            if policy.versions.capability in RELEASABLE_SEARCH_CAPABILITIES:
                active.append(row["grant_id"])
                if row["grant_id"] not in owed:
                    shares.append((row["grant_id"], authority))
    from . import sharing_readiness
    sharing_readiness.note_grants(index.root, active)   # OFF2N: what should serve; served only once proven
    wanted = []
    with SearchVerification(index.resolver, index.reviews) as verified:   # one closure and digest for the round
        for grant_id, authority in shares:
            if not index_path(index.root, grant_id).exists():
                wanted.append(grant_id)
                continue
            if not full:
                continue
            try:
                index.check_own(grant_id, authority, now=now, verified=verified, members=False)
            except PolicyError:
                wanted.append(grant_id)
    state["token"] = token
    if not wanted:
        return []
    asked = rebuilds.request(most_read_first(wanted, ledger.question_counts(now=now)))
    _log.info("start-up index restore asked for %d share builds", len(asked))
    return asked


def queue_missing_indexes(runtime) -> list[str]:
    """N3: at start, every active search share with no index here goes to the owner-change rebuild queue.

    Its owner change asked for that build (index_rebuilds.py), and the acknowledgement left before it ran, so a restart
    in between lost it; the restore never builds what it never saw published (condition 1 above), so the share would
    stay dark. Off with search off; never raises."""
    if not switches.on(switches.MESSAGE_SEARCH):
        return []
    try:
        rebuilds = runtime.index_rebuilds()
        return rebuilds.request_owed() + rebuilds.request_missing()      # BL-148: what a quit left owed, first
    except Exception as exc:  # noqa: BLE001 -- class name only
        _log.warning("missing search indexes not queued (%s)", type(exc).__name__)
        return []


def start_after_bind() -> bool:
    """A bind just made this node bound (A2A-1 §4.2 step 16): bring the loop up now, with no start-up delay and
    no restart. The runtime keeps one loop per process (``Runtime.refresh_loop``), so a start-up thread that
    comes later finds this one and starts no second copy."""
    return start_at_startup(delay=0)
