"""One switch module (any-to-any N1, decision D5): every sharing switch, its two defaults, its overrides, and bound.

The expectations below are written out by hand from the 1.4.4 inventory (E1 §4) and from D5, not read from the
module's table, so the table cannot grade itself. Each switch is observed where its feature reads it: the door
(does the request get past the switch to the relay-stamp check), the runtime accessor, the refresh loop's
settings, the family or the flag function the feature calls. The forced cases use each switch's one name, which
is the name 1.4.4 read: none was ever renamed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.permissions_v2.test_message_search_refusals import Socket
from topos.permissions_v2 import (ai_chat_capture, entailment_grounding, inferred_facts,
                                  interest_index, interest_relabel, journal_goal_field, permitted_derivation,
                                  protection_doorbell, search_timing, search_transport,
                                  switches)
from topos.permissions_v2 import source_proof
from topos.permissions_v2 import runtime as runtime_module
from topos.permissions_v2.canonical import PolicyError
from topos.permissions_v2.evidence_families import enabled_tables, family
from topos.permissions_v2.refresh_loop import RefreshSettings
from topos.storage.db import paths

P = "TOPOS_PERMISSIONS_V2_"
REAL_RESOLVE = paths.resolve_active_database
#: Every name 1.4.4 read (inventory E1 §4, 28 names in 19 files) and the related one sharing code reads, with what
#: an unset value meant there.
V144 = {
    P + "ENABLED": False, P + "CONFIG_PATH": None, P + "EVIDENCE_REVIEWS_ENABLED": True,
    P + "PROJECTION_REVIEWS_ENABLED": False, P + "IDENTITY_ATTESTATIONS_ENABLED": False,
    P + "INGEST_SNAPSHOTS_ENABLED": False, P + "INGEST_SNAPSHOT_ROOT": None, P + "MESSAGE_SEARCH_ENABLED": False,
    P + "MESSAGE_SEARCH_BATCH_ENABLED": False,
    P + "INDEX_RESTORE_ENABLED": False, P + "ASSESSMENT_CATCHUP_ENABLED": False,
    P + "INDEX_RESTORE_MIN_INTERVAL_SECONDS": 300, P + "ASSESSMENT_CATCHUP_MAX_PER_PASS": 500,
    P + "AUTO_RESYNC": True, P + "JOURNAL_SOURCES": False, P + "JOURNAL_GOAL_FIELD": False,
    P + "INTEREST_SOURCES": False, P + "INTEREST_RELABEL": True, P + "DERIVED_FACTS": False,
    P + "PERMITTED_DERIVATION": False, P + "ENTAILMENT_GROUNDING": False, P + "ENTAILMENT_MODEL_JUDGE": False,
    P + "ENTAILMENT_SENTENCE_REPORTING": False, P + "SEARCH_TIMINGS": False,
    "TOPOS_OWNER_CAPTURE_APP_IDS": ("chatgpt-shadow-extension",),
}
V150 = {**V144, P + "ANSWERS_ENABLED": False, P + "SELECTIVE_FACTS_ENABLED": False}
#: AQ158 (12 Oct 2026): six answer-quality measurement switches; each default was the behaviour before them.
V158 = {**V150, P + "ANSWER_SUBJECT_WORDS": True, P + "ANSWER_SUPPORT_JUDGE": False, P + "ANSWER_ITEMS": 8,
        P + "ANSWER_SHORT_WORD_NAMES": True, P + "ANSWER_QUESTION_ANCHOR": True, P + "ANSWER_SUPPORT_JUDGE_TEMPLATE": "v1"}
#: DF160 (13 Oct 2026, A2A-4 amendment 11, for 1.5.7): the candidate is the default. The two word rules and the
#: lower-case short-word binding are off, the support judge is on with template v3; the items stay at 8. Bound and
#: unbound alike (reading one costs no `is_bound()` stat); each old value is one environment line away.
V160 = {**V158, P + "ANSWER_SUBJECT_WORDS": False, P + "ANSWER_SUPPORT_JUDGE": True, P + "ANSWER_ITEMS": 8,
        P + "ANSWER_SHORT_WORD_NAMES": False, P + "ANSWER_QUESTION_ANCHOR": False, P + "ANSWER_SUPPORT_JUDGE_TEMPLATE": "v3"}
#: LA164 (13 Oct 2026, A2A-4 amendment 13): the lane moved the items to 16 with the wire's cap of cited records;
#: every other answer-quality switch keeps amendment 11's value.
V164 = {**V160, P + "ANSWER_ITEMS": 16}
ANSWER_QUALITY = sorted(name for name in V160 if name not in V150)
#: TR162 (13 Oct 2026, A2A-4 amendment 12): answers respect the question's time. Four switches, on by default bound
#: and unbound alike; the judge template's default moves to v4. 1.5.9 is one environment line away per switch.
V162 = {**V160, P + "ANSWER_SUPPORT_JUDGE_TEMPLATE": "v4", P + "ANSWER_TIME_SCOPE": True,
        P + "ANSWER_TIME_RETRIEVAL": True, P + "ANSWER_TIME_PROMPT": True, P + "ANSWER_TIME_GUARD": True}
#: What each TR162 name read before the lane (1.5.9): the template v3, and no time rule at all.
V159 = {P + "ANSWER_SUPPORT_JUDGE_TEMPLATE": "v3", P + "ANSWER_TIME_SCOPE": False, P + "ANSWER_TIME_RETRIEVAL": False,
        P + "ANSWER_TIME_PROMPT": False, P + "ANSWER_TIME_GUARD": False}
ANSWER_TIME = sorted(V159)
#: IN167 (13 Oct 2026, the integrated candidate; WS0's decision at integration): TR162's table with the items at 8,
#: not LA164's 16. LA164's battery counted three times the false sentences at 16 (22 against 7), so 16 is one
#: environment line away and not the default until a battery on the integrated branch shows it is no worse than 8.
#: The wire's cap of cited records stays 16.
V167 = {**V162, P + "ANSWER_ITEMS": 8}
#: D5: on a bound node with an empty environment, search, its batch form, the refresh loop and the kinds messages,
#: AI chats, journal entries, browsing interests, goals and relationships are on (with what they need: the owner's
#: "this is me" for relationships, the iMessage proof lane for messages); facts, entailment and every experiment-,
#: shadow- or lab-only switch stay off.
BOUND = {
    **V144,
    P + "ENABLED": True, P + "CONFIG_PATH": "permissions-v2/config.json",
    P + "IDENTITY_ATTESTATIONS_ENABLED": True, P + "INGEST_SNAPSHOTS_ENABLED": True,
    P + "INGEST_SNAPSHOT_ROOT": "permissions-v2/ingest-snapshots",
    P + "MESSAGE_SEARCH_ENABLED": True, P + "MESSAGE_SEARCH_BATCH_ENABLED": True,
    P + "INDEX_RESTORE_ENABLED": True, P + "ASSESSMENT_CATCHUP_ENABLED": True,
    P + "JOURNAL_SOURCES": True, P + "JOURNAL_GOAL_FIELD": True, P + "INTEREST_SOURCES": True,
}
BOOLEANS = sorted(name for name, value in V144.items() if isinstance(value, bool))
#: NR166 (13 Oct 2026): one owner-local diagnostic switch, off on every node; inert without SEARCH_TIMINGS
#: (`tests/permissions_v2/test_nr166_attribution.py` pins what it does).
V166 = {**V160, P + "SEARCH_ATTRIBUTION": False,
        # R1, off until an independent security review (`tests/permissions_v2/test_nr166_decide_outside_gate.py`).
        P + "DECIDE_OUTSIDE_GATE": False}
#: IN167 (the integrated candidate): every switch of the table is the union of the lanes'. TR162 added four and
#: moved the judge template (V162, with the items at 8: V167), NR166 added two (V166): 33 + 4 + 2 = 39.
#: Lane 172 (14 Oct 2026): inside a question's time window the window's other items follow the matched ones; on
#: bound and unbound alike, TR162's ranking one environment line away. 39 + 1 = 40.
V172 = {**V167, P + "ANSWER_TIME_FILL": True}
#: Lane CT176 (14 Oct 2026): the citation rule reads a range, a padded or a full-width bracket where it stands (on,
#: bound and unbound alike; off reads only 1.5.9's forms). 40 + 1 = 41.
V176 = {**V172, P + "ANSWER_CITATION_FORMS": True}
#: Lane GD-B (15 Oct 2026, grantee density): the name rule's closed non-person classes (weekday and month names, codes
#: in capitals, a function word after a comma) bind nobody; on, bound and unbound alike; off is 1.5.9's rule. 41 + 1 = 42.
VGDB = {**V176, P + "ANSWER_NAME_CLASSES": True}
#: Lane GD-A (15 Oct 2026, grantee density): the dense writer template v9 (7-12 sentences, 2-3 paragraphs, 2,048
#: tokens, paragraphs delivered); off, bound and unbound alike, until the density run clears it. 42 + 1 = 43.
VGDA = {**VGDB, P + "ANSWER_DENSE": False}
#: Lane GD-R (15 Oct 2026, grantee density round 2): answers mode's vector floor, in hundredths of cosine; 25 (1.5.9's
#: `search_lanes.VECTOR_FLOOR`), bound and unbound alike, until the density run clears a lower one. 43 + 1 = 44.
VGDR = {**VGDA, P + "ANSWER_VECTOR_FLOOR": 25}
#: Lane GD-A′ (15 Oct 2026, grantee density round 2): with ANSWER_DENSE on, template v10 (only sentences that answer
#: the question, up to twelve, 1-3 paragraphs); off, bound and unbound alike, and inert with ANSWER_DENSE off. 44 + 1 = 45.
VGDAP = {**VGDR, P + "ANSWER_DENSE_ON_QUESTION": False}
#: Lane GD-L (15 Oct 2026, grantee density round 3): a name no known person and not the owner carries has to be in one
#: cited item, not every one; off, bound and unbound alike; off is 1.5.9's rule. 45 + 1 = 46.
VGDL = {**VGDAP, P + "ANSWER_NAME_ONE_ITEM": False}
#: 1.5.10 (the owner's decision of 16 Oct 2026, after the grantee density runs): "30 records, name-rule fix, 'only
#: what's supported' wording and the 0.15 cut-off on; looser name rule off". GD-A and GD-A′ on (template v10), the
#: answers-mode vector floor 15 hundredths, the items 30; bound and unbound alike, no switch added (46). GD-B stays on
#: and GD-L off. Each of the four is 1.5.9's value again with one environment line (VGDL's off, off and 25, V167's 8).
V1510 = {**VGDL, P + "ANSWER_DENSE": True, P + "ANSWER_DENSE_ON_QUESTION": True, P + "ANSWER_VECTOR_FLOOR": 15,
         P + "ANSWER_ITEMS": 30}
#: Lane NR179 (15 Oct 2026; owner decisions D2, 15 Oct, and D1, 16 Oct: "8 seconds"): background builds hold for a
#: share's answer job, and the support judge keeps an 8 s reserve; on, bound and unbound alike. 46 + 2 = 48.
V179 = {**V1510, P + "ANSWER_HOLDS_BACKGROUND": True, P + "ANSWER_JUDGE_RESERVE_SECONDS": 8}
#: Lane NR186 (16 Oct 2026): an automatic-review pass keeps one Off-limits boundary for its rows, proven current at
#: each row; off bound and unbound, until the owner turns it on (`tests/permissions_v2/test_nr186_review_pass_boundary.py`).
#: 48 + 1 = 49, and its age cap:
V186 = {**V179, P + "REVIEW_PASS_BOUNDARY": False,
        # WS0's review of NR186: the kept boundary's age cap, in seconds (60 to 3600), inert while it is off. 50.
        P + "REVIEW_PASS_BOUNDARY_MAX_AGE_SECONDS": 600}
#: Lane NR187 (16 Oct 2026): the daemon sweep reuses an index's last True interest verdict while nothing it reads moved;
#: off bound and unbound alike. WS0's review (Q3) added how often it decides in full anyway: every 30th sweep. 50 + 2 = 52.
V187 = {**V186, P + "SWEEP_INTEREST_VERDICT": False, P + "SWEEP_INTEREST_VERDICT_FULL_EVERY": 30}
#: Lane NR183 (15 Oct 2026, plan O1, the owner's ruling D3): the owner lane of the inbound handler slots, off bound and
#: unbound alike until WS0 flips it, how many slots it keeps (4), how many shared ones the owner may borrow (2, after
#: WS0's review and DR-04) and which owner types are interactive (a closed list; read only while it is on). 52 + 4 = 56.
NR183_TYPES = ("query", "aggregate", "tools_retrieve", "get_sources", "get_analytics", "get_messages", "get_oplog",
               "get_table_rows", "get_table_schema", "get_table_count", "list_database_tables", "llm_generation",
               "upsert_home_chat_session", "delete_home_chat_session", "home_chat_memory")
V183 = {**V187, P + "OWNER_LANE": False, P + "OWNER_LANE_SLOTS": 4, P + "OWNER_LANE_SHARED_MAX": 2,
        P + "OWNER_LANE_TYPES": NR183_TYPES}
#: Lane NR188 (16 Oct 2026, DR-31): a member moved only by new data is withheld and the rest of the share index keeps
#: serving; on bound and unbound alike (owner ruling, 16 Oct, after the independent review). 56 + 1 = 57.
V188 = {**V183, P + "INDEX_NARROW_MEMBERS": True}
#: PR #136 (16 Oct 2026, the 1.5.10 answers follow-up), one layer on the final one, every switch off bound and
#: unbound alike: Fix A, a released record whose own shown text carries an Off-limits term is withheld from the
#: writer (57 + 1); G2, the tense guard drops a sentence that states as done what the cited items give only as an
#: intention (+ 1); G1, a question about a domain the grant denies, which no released item carries, is refused
#: before the model (+ 1); the lead connective trim, when the writer's lead sentence was dropped, takes one closed
#: opening connective off the first delivered sentence (+ 1). 57 + 4 = 61.
V136 = {**V188, P + "ANSWER_PROTECTED_ITEM_FILTER": False, P + "ANSWER_TENSE_GUARD": False,
        P + "ANSWER_DENIED_DOMAIN_REFUSAL": False, P + "ANSWER_LEAD_CONNECTIVE_TRIM": False}
#: verify-claim effort high (20 Oct 2026, the owner's rollout ruling): the interpreter's doors, off unbound and on
#: bound, and each grant's hourly allowance of model readings (120). 61 + 2 = 63.
VHIGH = {**V136, P + "TRUTH_INTERPRET_ENABLED": False, P + "TRUTH_INTERPRET_PER_GRANT_PER_HOUR": 120}
#: Fix 192 (22 Oct 2026, DR-34, widens DR-31): an AI-chat line whose own stored row was rewritten stays withheld
#: instead of its whole share index going; off bound and unbound alike until the owner rules the default. 63 + 1 = 64.
VOWN = {**VHIGH, P + "INDEX_NARROW_OWN_ROW_EDITS": True}
#: Kept questions Wave 2 (lane OFF2N; the owner's ruling D-10 of 23 Oct 2026, "on with its built settings"): the NR183
#: owner lane on, bound and unbound alike, with its built slots, cap and types unchanged; and the yield rule's kill
#: switch (OD-13: background pauses for the owner's own chat), on bound and unbound alike. 64 + 1 = 65.
VOFF2 = {**VOWN, P + "OWNER_LANE": True, P + "BACKGROUND_YIELDS_TO_OWNER": True}
#: DR-70 (5 Nov 2026, widens DR-31; the owner's ruling "Narrow on drift"): a browsing interest that is no longer the
#: member its build admitted is withheld on its own instead of its whole share index going; on bound and unbound
#: alike, read only while INDEX_NARROW_MEMBERS is on. 65 + 1 = 66.
VDR70 = {**VOFF2, P + "INDEX_NARROW_INTERESTS": True}
#: Grant response quality (11 Nov 2026, the parts of topos#102 that need no model to decide), every switch off bound
#: and unbound alike until a battery with the real writer and real embeddings measures it: the word lane also matches
#: a query word's regular plural or singular (+ 1), leaves a request's own words out of the query (+ 1), and the
#: answer prompt shares its room for the items' text between them and cuts at a sentence end (+ 1). 66 + 3 = 69.
V102 = {**VDR70, P + "SEARCH_PLURAL_FOLD": False, P + "SEARCH_REQUEST_WORDS": False,
        P + "ANSWER_SHARED_CONTEXT": False}
#: DR-81 (3 Dec 2026): proof of origin comes with every source by default, on bound and unbound alike (+ 1).
#: 69 + 1 = 70.
VDR81 = {**V102, P + "SOURCE_PROOF_DEFAULT": True}
TABLE = {**V166, **VDR81}


@pytest.fixture(autouse=True)
def empty_environment(monkeypatch):
    """No switch set, nothing remembered about bound, and no warning remembered as already given."""
    for name in switches.BY_NAME:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(switches, "_unreadable_logged", set())
    switches.forget_bound()
    yield
    switches.forget_bound()


@pytest.fixture
def state(monkeypatch):
    """Pin the node's state for the table: state(True) is bound, state(False) is not."""
    def pin(bound: bool):
        monkeypatch.setattr(switches, "is_bound", lambda env=None: bound)
    return pin


# --- where each switch is observed ---------------------------------------------------------------------------------

def _gate(call) -> str:
    """The code a runtime accessor refuses with, or "past" once it got beyond its switches."""
    try:
        call()
    except PolicyError as exc:
        return exc.code
    except Exception:  # noqa: BLE001 -- it went on to work the bare runtime below cannot do: past the switch
        return "past"
    return "past"


def _bare_runtime(tmp_path) -> runtime_module.Runtime:
    canonical = tmp_path / "bare" / "canonical.db"
    canonical.parent.mkdir(exist_ok=True)
    rt = object.__new__(runtime_module.Runtime)
    rt.__dict__.update(pid=os.getpid(), evidence_review_store_path=None, projection_review_store_path=None,
                       _evidence_review_runtime=None, _projection_review_runtime=None, _ingestion_service=None,
                       _ingestion_snapshot_root=None, _identity_service=None, _canonical_floor=None,
                       _message_search_index=None, _sweeper=None, _refresh=None,
                       protocol=SimpleNamespace(canonical_database=canonical, canonical_floor=None))
    return rt


def _past_door(monkeypatch, module, dispatch, message_type) -> bool:
    """Whether a frame gets past the door's switch: the relay stamp is checked only after it."""
    stamped = []
    monkeypatch.setattr(module, "verify_relay_stamp", lambda message: stamped.append(message) and None)
    socket = Socket()
    asyncio.run(dispatch(socket, {"id": "n1-probe", "type": message_type, "payload": {}}))
    assert [json.loads(frame)["status"] for frame in socket.sent] == ["error"]   # the uniform refusal either way
    return bool(stamped)


def observe(name, monkeypatch, tmp_path):
    """The value the feature reading `name` sees now. Prerequisites a feature has are set on by hand."""
    def need(*names):
        for needed in names:
            monkeypatch.setenv(needed, "true")

    if name == P + "ENABLED":
        return _gate(runtime_module.get_runtime) != "permissions_v2_disabled"
    if name == P + "CONFIG_PATH":
        located = switches.explicit(switches.CONFIG_PATH)
        return located if located is not None else switches.default(switches.CONFIG_PATH) if switches.is_bound() \
            else None
    if name == P + "EVIDENCE_REVIEWS_ENABLED":
        need(P + "ENABLED")
        return _gate(_bare_runtime(tmp_path).evidence_reviews) != "evidence_reviews_disabled"
    if name == P + "PROJECTION_REVIEWS_ENABLED":
        return _gate(_bare_runtime(tmp_path).projection_reviews) != "projection_reviews_disabled"
    if name == P + "IDENTITY_ATTESTATIONS_ENABLED":
        need(P + "ENABLED")
        return _gate(_bare_runtime(tmp_path).identity_attestations) != "identity_attestations_disabled"
    if name == P + "INGEST_SNAPSHOTS_ENABLED":
        need(P + "ENABLED")
        return _gate(_bare_runtime(tmp_path).ingestion) != "ingest_snapshots_disabled"
    if name == P + "INGEST_SNAPSHOT_ROOT":
        need(P + "ENABLED", P + "INGEST_SNAPSHOTS_ENABLED")
        rt = _bare_runtime(tmp_path)
        if _gate(rt.ingestion) == "ingest_snapshots_not_configured":
            return None
        return str(Path(switches.snapshot_root(rt.protocol.canonical_database))
                   .relative_to(rt.protocol.canonical_database.parent))
    if name == P + "MESSAGE_SEARCH_ENABLED":
        return _past_door(monkeypatch, search_transport, search_transport.dispatch_message_search,
                          search_transport.MESSAGE_TYPE)
    if name == P + "MESSAGE_SEARCH_BATCH_ENABLED":
        need(P + "MESSAGE_SEARCH_ENABLED")
        door = _past_door(monkeypatch, search_transport, search_transport.dispatch_message_search_batch,
                          search_transport.BATCH_MESSAGE_TYPE)
        assert search_transport.batch_capability_version() == (1 if door else 0)   # the heartbeat says the same
        return door
    if name == P + "INDEX_RESTORE_ENABLED":
        return RefreshSettings.from_env().restore
    if name == P + "ASSESSMENT_CATCHUP_ENABLED":
        need(P + "INDEX_RESTORE_ENABLED")
        return RefreshSettings.from_env().catchup
    if name == P + "INDEX_RESTORE_MIN_INTERVAL_SECONDS":
        return int(RefreshSettings.from_env().min_interval)
    if name == P + "ASSESSMENT_CATCHUP_MAX_PER_PASS":
        return RefreshSettings.from_env().max_assessed
    if name == P + "AUTO_RESYNC":
        return protection_doorbell.enabled()
    if name == P + "JOURNAL_SOURCES":
        return family("journal_entries").enabled()
    if name == P + "JOURNAL_GOAL_FIELD":
        return journal_goal_field.enabled()
    if name == P + "INTEREST_SOURCES":
        return interest_index.enabled()
    if name == P + "INTEREST_RELABEL":
        return interest_relabel.enabled()
    if name == P + "DERIVED_FACTS":
        need(P + "JOURNAL_SOURCES")
        return inferred_facts.enabled()
    if name == P + "PERMITTED_DERIVATION":
        return permitted_derivation.enabled()
    if name == P + "ENTAILMENT_GROUNDING":
        return entailment_grounding.enabled()
    if name == P + "ENTAILMENT_MODEL_JUDGE":
        need(P + "ENTAILMENT_GROUNDING")
        return entailment_grounding.model_judge_enabled()
    if name == P + "ENTAILMENT_SENTENCE_REPORTING":
        return entailment_grounding.sentence_scoped_reporting()
    if name == P + "SEARCH_TIMINGS":
        return search_timing.enabled()
    if name == "TOPOS_OWNER_CAPTURE_APP_IDS":
        return tuple(sorted(ai_chat_capture._od39_app_ids()))
    if name == P + "SOURCE_PROOF_DEFAULT":
        return source_proof.enabled()
    raise AssertionError(f"no observation for {name}")


# --- the table -----------------------------------------------------------------------------------------------------

def test_the_table_holds_every_name_1_4_4_read_and_no_other():
    assert set(switches.BY_NAME) == set(TABLE)
    assert len(switches.SWITCHES) == len(TABLE) == 70
    assert sum(name.startswith(P) for name in switches.BY_NAME) == 69
    for item in switches.SWITCHES:
        assert item.purpose and item.kind in ("bool", "int", "choice", "path", "list"), item.name


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_effort_high_interpreter_is_off_unbound_on_bound_and_its_allowance_takes_a_floor(bound, state, monkeypatch):
    from topos.permissions_v2 import truth_statement
    state(bound)
    need = lambda: monkeypatch.setenv(P + "MESSAGE_SEARCH_ENABLED", "true")
    need()
    assert switches.on(switches.TRUTH_INTERPRET) is bound and truth_statement.enabled() is bound
    monkeypatch.setenv(P + "TRUTH_INTERPRET_ENABLED", "false" if bound else "true")
    assert truth_statement.enabled() is not bound
    monkeypatch.setenv(P + "MESSAGE_SEARCH_ENABLED", "false")
    assert truth_statement.enabled() is False                               # needs knowledge search
    assert switches.number(switches.TRUTH_INTERPRET_PER_GRANT_PER_HOUR) == 120
    monkeypatch.setenv(P + "TRUTH_INTERPRET_PER_GRANT_PER_HOUR", "0")
    assert switches.number(switches.TRUTH_INTERPRET_PER_GRANT_PER_HOUR) == 1


def test_answer_switch_is_closed_unbound_and_on_when_bound(state, monkeypatch):
    state(False)
    assert not switches.on(switches.ANSWERS)
    state(True)
    assert switches.on(switches.ANSWERS)
    monkeypatch.setenv(P + "ANSWERS_ENABLED", "false")
    assert not switches.on(switches.ANSWERS)


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
@pytest.mark.parametrize("name", ANSWER_QUALITY)
def test_each_answer_quality_switch_takes_its_1_5_10_default_bound_or_not(name, bound, state):
    """DF160: the table's own values, written out by hand above, and what `value` reads with nothing set. Amendment
    11's for every switch but two: TR162 moved the judge template on to v4, and 1.5.10 (the owner's decision of 16 Oct
    2026) the items to 30. Amendment 11 kept the items at 8, LA164 moved them to 16 (V164) and the integration back to
    8 (V167), so the items are the one switch amendment 11 did not move."""
    state(bound)
    item = switches.lookup(name)
    assert item.unbound == item.bound == V1510[name], name
    assert switches.value(name) == V1510[name], name
    assert V158[name] != V160[name] or name == P + "ANSWER_ITEMS"       # amendment 11 moved every switch but the items
    assert V1510[name] == V167[name] or name == P + "ANSWER_ITEMS"      # and of these 1.5.10 moved only the items


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_nr183_owner_lane_is_on_bound_or_not_and_keeps_four_slots(bound, state, monkeypatch):
    """NR183, on since Wave 2 of kept questions (D-10): on with nothing set, read without an `is_bound()` stat; off
    is one environment line, and the count it keeps is at least one (`tests/topos/test_nr183_owner_lane.py` pins what
    the lane does). Its built settings are NR183's: 4 kept, at most 2 borrowed, the 15 types."""
    state(bound)
    lane, slots = P + "OWNER_LANE", P + "OWNER_LANE_SLOTS"
    shared, types = P + "OWNER_LANE_SHARED_MAX", P + "OWNER_LANE_TYPES"
    assert V183[lane] is False and VOFF2[lane] is True
    assert switches.lookup(lane).unbound == switches.lookup(lane).bound == VOFF2[lane] is True
    assert switches.lookup(slots).unbound == switches.lookup(slots).bound == V183[slots] == 4
    assert switches.lookup(shared).unbound == switches.lookup(shared).bound == V183[shared] == 2
    assert switches.lookup(types).unbound == switches.lookup(types).bound == V183[types]
    assert switches.on(lane) is True and switches.number(slots) == 4 and switches.number(shared) == 2
    assert switches.entries(types) == NR183_TYPES
    monkeypatch.setenv(lane, "false")
    assert switches.on(lane) is False
    monkeypatch.setenv(lane, "true")
    monkeypatch.setenv(slots, "0")
    monkeypatch.setenv(shared, "0")
    monkeypatch.setenv(types, " query , aggregate ,")
    assert switches.on(lane) is True and switches.number(slots) == 1 and switches.number(shared) == 0
    assert switches.entries(types) == ("query", "aggregate")


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_ct176_citation_forms_are_on_bound_or_not_and_off_is_one_environment_line(bound, state, monkeypatch):
    """CT176: on with nothing set, read without an `is_bound()` stat; off (1.5.9's parse) is one environment line."""
    state(bound)
    name = P + "ANSWER_CITATION_FORMS"
    item = switches.lookup(name)
    assert item.unbound == item.bound == V176[name] is True
    assert switches.value(name) is True
    monkeypatch.setenv(name, "false")
    assert switches.value(name) is False


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_nr188_narrow_members_switch_is_on_bound_or_not_and_off_is_one_environment_line(bound, state, monkeypatch):
    """NR188: on with nothing set (owner ruling, 16 Oct), read without an `is_bound()` stat; off is one environment
    line, which is main's whole-index drop."""
    state(bound)
    name = P + "INDEX_NARROW_MEMBERS"
    item = switches.lookup(name)
    assert item.unbound == item.bound == V188[name] is True
    assert switches.on(name) is True
    monkeypatch.setenv(name, "false")
    assert switches.on(name) is False


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_dr70_narrow_interests_switch_is_on_bound_or_not_and_off_is_one_environment_line(bound, state, monkeypatch):
    """DR-70: on with nothing set, bound or not (owner ruling of 5 Nov 2026), read without an `is_bound()` stat; off
    (1.5.44: a drifted interest removes the whole index) is one environment line. Read only while INDEX_NARROW_MEMBERS
    is on."""
    state(bound)
    name = P + "INDEX_NARROW_INTERESTS"
    item = switches.lookup(name)
    assert item.unbound == item.bound == VDR70[name] is True
    assert switches.on(name) is True
    monkeypatch.setenv(name, "false")
    assert switches.on(name) is False


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_own_row_edit_switch_is_on_bound_or_not_and_off_is_one_environment_line(bound, state, monkeypatch):
    """Fix 192 (DR-34): on with nothing set, bound or not, since 1.5.16 (owner ruling 22 Oct 2026), read without an
    `is_bound()` stat; off (1.5.15: an own-row edit removes the whole index) is one environment line. Read only while
    INDEX_NARROW_MEMBERS is on."""
    state(bound)
    name = P + "INDEX_NARROW_OWN_ROW_EDITS"
    item = switches.lookup(name)
    assert item.unbound == item.bound == VOWN[name] is True
    assert switches.on(name) is True
    monkeypatch.setenv(name, "false")
    assert switches.on(name) is False


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_gdb_name_classes_are_on_bound_or_not_and_off_is_one_environment_line(bound, state, monkeypatch):
    """GD-B: on with nothing set, read without an `is_bound()` stat; off (1.5.9's name rule) is one environment line."""
    state(bound)
    name = P + "ANSWER_NAME_CLASSES"
    item = switches.lookup(name)
    assert item.unbound == item.bound == VGDB[name] is True
    assert switches.value(name) is True
    monkeypatch.setenv(name, "false")
    assert switches.value(name) is False


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_gda_dense_template_is_on_bound_or_not_and_off_is_one_environment_line(bound, state, monkeypatch):
    """GD-A: on with nothing set since 1.5.10, read without an `is_bound()` stat; off (1.5.9's template v8) is one
    environment line, and removing it is on again."""
    state(bound)
    name = P + "ANSWER_DENSE"
    item = switches.lookup(name)
    assert item.unbound == item.bound == V1510[name] is True
    assert VGDA[name] is False                                            # the lane's default, 1.5.9's template
    assert switches.value(name) is True
    monkeypatch.setenv(name, "false")
    assert switches.value(name) is False
    monkeypatch.setenv(name, "true")
    assert switches.value(name) is True
    monkeypatch.delenv(name)
    assert switches.value(name) is True


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_gdr_answer_vector_floor_is_1_5_10s_15_bound_or_not_and_1_5_9s_25_is_one_environment_line(bound, state,
                                                                                                       monkeypatch):
    """GD-R: 15 hundredths with nothing set since 1.5.10, read without an `is_bound()` stat; 1.5.9's 25 is one line,
    and removing it is 15 again."""
    state(bound)
    name = P + "ANSWER_VECTOR_FLOOR"
    item = switches.lookup(name)
    assert item.kind == "int" and item.floor == 0
    assert item.unbound == item.bound == V1510[name] == 15
    assert VGDR[name] == 25                                               # the lane's default, 1.5.9's floor
    assert switches.value(name) == 15
    monkeypatch.setenv(name, "25")
    assert switches.value(name) == 25
    monkeypatch.setenv(name, "10")
    assert switches.value(name) == 10
    monkeypatch.delenv(name)
    assert switches.value(name) == 15


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_gda_prime_on_question_template_is_on_bound_or_not_and_off_is_one_environment_line(bound, state,
                                                                                                monkeypatch):
    """GD-A′: on with nothing set since 1.5.10 (v10 under ANSWER_DENSE, v8 without), read without an `is_bound()`
    stat; off (v9 under ANSWER_DENSE) is one environment line, and removing it is on again."""
    state(bound)
    name = P + "ANSWER_DENSE_ON_QUESTION"
    item = switches.lookup(name)
    assert item.unbound == item.bound == V1510[name] is True
    assert VGDAP[name] is False                                           # the lane's default
    assert switches.value(name) is True
    monkeypatch.setenv(name, "false")
    assert switches.value(name) is False
    monkeypatch.setenv(name, "true")
    assert switches.value(name) is True
    monkeypatch.delenv(name)
    assert switches.value(name) is True


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_gdl_name_in_one_item_is_off_bound_or_not_and_on_is_one_environment_line(bound, state, monkeypatch):
    """GD-L: off with nothing set (every name in every cited item, 1.5.9's rule), read without an `is_bound()` stat;
    on is one environment line."""
    state(bound)
    name = P + "ANSWER_NAME_ONE_ITEM"
    item = switches.lookup(name)
    assert item.unbound == item.bound == VGDL[name] is False
    assert switches.value(name) is False
    monkeypatch.setenv(name, "true")
    assert switches.value(name) is True


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_fix_a_protected_item_filter_is_off_bound_or_not_and_on_is_one_environment_line(bound, state, monkeypatch):
    """Fix A: off with nothing set (every released record reaches the writer, 1.5.9's prompt), read without an
    `is_bound()` stat; on is one environment line."""
    state(bound)
    name = P + "ANSWER_PROTECTED_ITEM_FILTER"
    item = switches.lookup(name)
    assert item.kind == "bool"
    assert item.unbound == item.bound == V136[name] is False
    assert switches.value(name) is False
    monkeypatch.setenv(name, "true")
    assert switches.value(name) is True


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_g2_tense_guard_is_off_bound_or_not_and_on_is_one_environment_line(bound, state, monkeypatch):
    """G2: off with nothing set (no tense check, the receipt of before), read without an `is_bound()` stat; on is one
    environment line."""
    state(bound)
    name = P + "ANSWER_TENSE_GUARD"
    item = switches.lookup(name)
    assert item.unbound == item.bound == V136[name] is False
    assert switches.value(name) is False
    monkeypatch.setenv(name, "true")
    assert switches.value(name) is True


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_g1_denied_domain_refusal_is_off_bound_or_not_and_on_is_one_environment_line(bound, state, monkeypatch):
    """G1: off with nothing set (no question refused for its domain, 1.5.9's answers), read without an `is_bound()`
    stat; on is one environment line (`tests/permissions_v2/test_answer_denied_domain.py` pins what it does)."""
    state(bound)
    name = P + "ANSWER_DENIED_DOMAIN_REFUSAL"
    item = switches.lookup(name)
    assert item.unbound == item.bound == V136[name] is False
    assert switches.value(name) is False
    monkeypatch.setenv(name, "true")
    assert switches.value(name) is True


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
@pytest.mark.parametrize("short", ["SEARCH_PLURAL_FOLD", "SEARCH_REQUEST_WORDS", "ANSWER_SHARED_CONTEXT"])
def test_the_grant_response_quality_switches_are_off_bound_or_not_and_on_is_one_environment_line(
        short, bound, state, monkeypatch):
    """The parts of topos#102 that need no model: off with nothing set (the word lane, the prompt and the receipt of
    1.5.49), read without an `is_bound()` stat; on is one environment line each
    (`tests/permissions_v2/test_search_word_lane_options.py` and `test_answer_shared_context.py` pin what they do)."""
    state(bound)
    name = P + short
    item = switches.lookup(name)
    assert item.kind == "bool"
    assert item.unbound == item.bound == V102[name] is False
    assert switches.value(name) is False
    monkeypatch.setenv(name, "true")
    assert switches.value(name) is True


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_lead_connective_trim_is_off_bound_or_not_and_on_is_one_environment_line(bound, state, monkeypatch):
    """Lead connective trim: off with nothing set (the answer as written, the receipt of before), read without an
    `is_bound()` stat; on is one environment line (`tests/permissions_v2/test_answer_lead_connective_trim.py` pins
    what it does)."""
    state(bound)
    name = P + "ANSWER_LEAD_CONNECTIVE_TRIM"
    item = switches.lookup(name)
    assert item.kind == "bool"
    assert item.unbound == item.bound == V136[name] is False
    assert switches.value(name) is False
    monkeypatch.setenv(name, "true")
    assert switches.value(name) is True


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_items_take_thirty_without_and_la164s_sixteen_or_1_5_9s_eight_from_the_environment(bound, state,
                                                                                                monkeypatch):
    """1.5.10: 30 with nothing set, bound or not; LA164's 16 and IN167's (1.5.9's) 8 are each one environment line,
    and removing it is 30 again."""
    state(bound)
    name = P + "ANSWER_ITEMS"
    assert switches.value(name) == V1510[name] == 30
    monkeypatch.setenv(name, str(V164[name]))
    assert switches.value(name) == V164[name] == 16
    monkeypatch.setenv(name, str(V167[name]))
    assert switches.value(name) == V167[name] == 8
    monkeypatch.delenv(name)
    assert switches.value(name) == 30


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_items_reach_answer_protocol_4s_thirty_and_no_further(bound, state, monkeypatch):
    """Answer protocol 4: the items run 1 to 30 (a v4 asker's cap of cited records); 30 is the default since 1.5.10
    (8 before), and a setting above 30 is read as 30 by the answer path (`answer_generation.k_answer`)."""
    from topos.permissions_v2.answer_generation import K_ANSWER_CEILING, k_answer
    state(bound)
    name = P + "ANSWER_ITEMS"
    item = switches.lookup(name)
    assert "1 to 30" in item.purpose and "1 to 24" not in item.purpose
    assert switches.value(name) == item.unbound == item.bound == 30 and k_answer() == K_ANSWER_CEILING == 30
    monkeypatch.setenv(name, "8")
    assert switches.value(name) == 8 and k_answer() == 8
    monkeypatch.setenv(name, "30")
    assert switches.value(name) == 30 and k_answer() == K_ANSWER_CEILING == 30
    monkeypatch.setenv(name, "31")
    assert switches.value(name) == 31 and k_answer() == 30


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_1_5_10_grantee_answer_defaults_are_the_owners_decision_of_16_oct_2026(bound, state, monkeypatch):
    """The owner's decision of 16 Oct 2026 for 1.5.10, as written in chat: "30 records, name-rule fix, 'only what's
    supported' wording and the 0.15 cut-off on; looser name rule off". The four values that moved, together, written
    out here by hand: the dense template and its on-question wording on (v10; v12 for an asker that accepts answer
    protocol 4), the answers-mode vector floor 15 hundredths, the items 30. The name-rule fix (GD-B) stays on and the
    looser name rule (GD-L) off. Bound and unbound alike; setting the four back is 1.5.9 (v8, 0.25, 8 items)."""
    from topos.permissions_v2.answer_generation import k_answer, writer_template
    from topos.permissions_v2.search_release import answer_vector_floor
    state(bound)
    decided = {P + "ANSWER_DENSE": True, P + "ANSWER_DENSE_ON_QUESTION": True, P + "ANSWER_VECTOR_FLOOR": 15,
               P + "ANSWER_ITEMS": 30, P + "ANSWER_NAME_CLASSES": True, P + "ANSWER_NAME_ONE_ITEM": False}
    for name, value in decided.items():
        item = switches.lookup(name)
        assert item.unbound == item.bound == switches.value(name) == value, name
    # What the answer path reads with nothing set.
    assert writer_template() == "topos-answer-template/v10" and writer_template(30) == "topos-answer-template/v12"
    assert answer_vector_floor() == 0.15 and k_answer() == 30
    # 1.5.9's settings, one environment line each.
    for name, old in ((P + "ANSWER_DENSE", "false"), (P + "ANSWER_DENSE_ON_QUESTION", "false"),
                      (P + "ANSWER_VECTOR_FLOOR", "25"), (P + "ANSWER_ITEMS", "8")):
        monkeypatch.setenv(name, old)
    assert writer_template() == writer_template(30) == "topos-answer-template/v8"
    assert answer_vector_floor() == 0.25 and k_answer() == 8


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
@pytest.mark.parametrize("name", ANSWER_TIME)
def test_each_answer_time_switch_takes_amendment_12s_default_and_its_1_5_9_value_from_the_environment(name, bound, state,
                                                                                                       monkeypatch):
    """TR162: on (v4) with nothing set, bound or not, read without an `is_bound()` stat; 1.5.9's value when set."""
    state(bound)
    item = switches.lookup(name)
    assert item.unbound == item.bound == V162[name] != V159[name], name
    assert switches.value(name) == V162[name], name
    old = V159[name]
    monkeypatch.setenv(name, str(old).lower() if isinstance(old, bool) else str(old))
    assert switches.value(name) == old, name


@pytest.mark.parametrize("name", ANSWER_QUALITY)
def test_each_answer_quality_switch_still_takes_its_1_5_6_value_from_the_environment(name, state, monkeypatch):
    state(True)
    old = V158[name]
    monkeypatch.setenv(name, str(old).lower() if isinstance(old, bool) else str(old))
    assert switches.value(name) == old, name


@pytest.mark.parametrize("name", sorted(V144))
def test_each_switch_reads_as_1_4_4_on_a_node_that_is_not_bound(name, state, monkeypatch, tmp_path):
    state(False)
    item = switches.lookup(name)
    assert item.unbound == V144[name] or item.kind == "path"
    assert observe(name, monkeypatch, tmp_path) == V144[name]


@pytest.mark.parametrize("name", sorted(V144))
def test_each_switch_takes_its_d5_default_on_a_bound_node(name, state, monkeypatch, tmp_path):
    state(True)
    assert switches.lookup(name).bound == BOUND[name]
    assert observe(name, monkeypatch, tmp_path) == BOUND[name]


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
@pytest.mark.parametrize("name", BOOLEANS)
def test_each_old_name_forces_its_switch_on_and_off(name, bound, state, monkeypatch, tmp_path):
    state(bound)
    for written, expected in (("true", True), ("false", False), ("TRUE", True), (" false ", False)):
        monkeypatch.setenv(name, written)
        assert observe(name, monkeypatch, tmp_path) is expected, (name, written)
        monkeypatch.delenv(name)
        for dependency in [n for n in switches.BY_NAME if n != name]:
            monkeypatch.delenv(dependency, raising=False)


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_numbers_and_the_choice_take_their_old_names(bound, state, monkeypatch, tmp_path):
    state(bound)
    monkeypatch.setenv(P + "INDEX_RESTORE_MIN_INTERVAL_SECONDS", "120")
    monkeypatch.setenv(P + "ASSESSMENT_CATCHUP_MAX_PER_PASS", "40")
    assert (RefreshSettings.from_env().min_interval, RefreshSettings.from_env().max_assessed) == (120.0, 40)
    monkeypatch.setenv(P + "INDEX_RESTORE_MIN_INTERVAL_SECONDS", "5")         # raised to its floor
    monkeypatch.setenv(P + "ASSESSMENT_CATCHUP_MAX_PER_PASS", "0")
    assert (RefreshSettings.from_env().min_interval, RefreshSettings.from_env().max_assessed) == (60.0, 1)
    monkeypatch.setenv("TOPOS_OWNER_CAPTURE_APP_IDS", "some-other-app")
    assert observe("TOPOS_OWNER_CAPTURE_APP_IDS", monkeypatch, tmp_path) == ("some-other-app",)
    monkeypatch.setenv("TOPOS_OWNER_CAPTURE_APP_IDS", "")                       # blank names no app, bound or not
    assert observe("TOPOS_OWNER_CAPTURE_APP_IDS", monkeypatch, tmp_path) == ()


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_paths_take_their_old_names(bound, state, monkeypatch, tmp_path):
    state(bound)
    rt = _bare_runtime(tmp_path)
    expected = rt.protocol.canonical_database.parent / "permissions-v2" / "ingest-snapshots"
    monkeypatch.setenv(P + "ENABLED", "true")
    monkeypatch.setenv(P + "INGEST_SNAPSHOTS_ENABLED", "true")
    monkeypatch.setenv(P + "INGEST_SNAPSHOT_ROOT", str(expected))
    assert _gate(rt.ingestion) == "past"
    monkeypatch.setenv(P + "INGEST_SNAPSHOT_ROOT", str(tmp_path / "elsewhere"))     # set, and wrong, even when bound
    assert _gate(rt.ingestion) == "ingest_snapshots_not_configured"
    monkeypatch.setenv(P + "CONFIG_PATH", "relative/config.json")
    assert _gate(runtime_module.get_runtime) == "beta_configuration_required"
    missing = tmp_path / "missing" / "config.json"
    monkeypatch.setenv(P + "CONFIG_PATH", str(missing))
    with pytest.raises(FileNotFoundError):                                        # as 1.4.4: the path is the path
        runtime_module.get_runtime()


# --- the one parser ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, reading", [
    (None, None), ("", None), ("   ", None),
    ("true", True), ("TRUE", True), (" True ", True), ("1", True), ("yes", True), ("on", True), ("ON", True),
    ("false", False), ("0", False), ("no", False), ("off", False), (" OFF ", False),
    ("enabled", False), ("2", False), ("maybe", False), ("tru", False),
])
def test_one_reading_for_every_on_off_switch(raw, reading):
    for item in switches.SWITCHES:
        if item.kind == "bool":
            assert switches.parse(item, raw) is reading, (item.name, raw)


@pytest.mark.parametrize("raw, reading", [
    (None, None), ("", None), ("120", 120), (" 120 ", 120), ("0300", 300), ("5", 60),
    ("-5", None), ("+300", None), ("1e3", None), ("300.0", None), ("３００", None), ("²", None), ("ten", None),
])
def test_one_reading_for_numbers(raw, reading):
    assert switches.parse(switches.INDEX_RESTORE_MIN_INTERVAL, raw) == reading


def test_one_reading_for_choices_paths_and_lists():
    # 1.5.0 removed the table's one choice (the shadow audit's labeler). The parser still reads the kind, so its
    # rule is pinned on a row made here: only a named value counts, case and space folded, anything else is nothing.
    a_choice = switches.Switch(name=P + "A_CHOICE_MADE_FOR_THIS_TEST", kind="choice", unbound=None, bound=None,
                               purpose="a test row", choices=("local",))
    assert [switches.parse(a_choice, raw) for raw in (None, "", "local", " LOCAL ", "true", "qwen")] \
        == [None, None, "local", "local", None, None]
    assert switches.choice(a_choice, {a_choice.name: " Local "}) == "local"
    assert switches.choice(a_choice, {a_choice.name: "qwen"}) is None and switches.choice(a_choice, {}) is None
    with pytest.raises(TypeError):
        switches.choice(switches.CONFIG_PATH)
    assert [switches.parse(switches.CONFIG_PATH, raw) for raw in (None, "", "  ", "/a/b c.json", " /a")] \
        == [None, None, None, "/a/b c.json", " /a"]                       # a path is taken as written
    assert [switches.parse(switches.OWNER_CAPTURE_APP_IDS, raw) for raw in (None, "", " a , b:src ,, ")] \
        == [None, (), ("a", "b:src")]


def test_a_value_the_node_cannot_read_is_off_and_logged_by_name_only(monkeypatch, caplog):
    odd_value = "maybe-" + secrets.token_hex(4)
    with caplog.at_level(logging.WARNING, logger="topos.permissions_v2.switches"):
        monkeypatch.setenv(P + "MESSAGE_SEARCH_ENABLED", odd_value)
        assert search_transport._enabled() is False
        assert search_transport._enabled() is False
    lines = [record.getMessage() for record in caplog.records]
    assert len(lines) == 1 and P + "MESSAGE_SEARCH_ENABLED" in lines[0] and odd_value not in lines[0]


def test_an_unreadable_value_never_shares_more_even_on_a_bound_node(state, monkeypatch):
    state(True)
    for item in switches.SWITCHES:
        if item.kind == "bool":
            monkeypatch.setenv(item.name, "maybe")
            assert switches.on(item) is False, item.name


def test_the_1_4_4_parsers_disagreed_and_these_are_the_differences(state):
    """Every input on which some 1.4.4 parser read differently from the one parser now (listed in the N1 report)."""
    state(False)
    exact = [P + n for n in ("ENABLED", "PROJECTION_REVIEWS_ENABLED", "IDENTITY_ATTESTATIONS_ENABLED",
                             "INGEST_SNAPSHOTS_ENABLED", "MESSAGE_SEARCH_ENABLED", "MESSAGE_SEARCH_BATCH_ENABLED",
                             "INDEX_RESTORE_ENABLED",
                             "ASSESSMENT_CATCHUP_ENABLED", "ENTAILMENT_GROUNDING", "ENTAILMENT_MODEL_JUDGE",
                             "ENTAILMENT_SENTENCE_REPORTING", "SEARCH_TIMINGS",
                             "JOURNAL_GOAL_FIELD", "PERMITTED_DERIVATION")]
    for name in exact:                                       # 1.4.4: only "true" (any case) was on
        for raw in ("1", "yes", "on"):
            assert switches.on(name, {name: raw}) is True    # was off
    for name in exact[:15]:                                  # these did not strip: " true" was off
        assert switches.on(name, {name: " true "}) is True
    reviews = P + "EVIDENCE_REVIEWS_ENABLED"                 # 1.4.4: unset on, anything but "true" off
    assert [switches.on(reviews, {reviews: raw}) for raw in ("1", "yes", "on", "", " true ")] == [True] * 5
    for name in (P + "AUTO_RESYNC", P + "INTEREST_RELABEL"):  # 1.4.4: on unless 0/false/off/no
        assert switches.on(name, {name: "maybe"}) is False   # was on
        assert switches.on(name, {name: ""}) is True         # unchanged: blank keeps the default
    minimum = P + "INDEX_RESTORE_MIN_INTERVAL_SECONDS"       # 1.4.4: str.isdecimal() or the default
    assert switches.number(minimum, {minimum: " 120 "}) == 120   # was the default
    assert switches.number(minimum, {minimum: "１２０"}) == 300    # 1.4.4 read these fullwidth digits as 120


# --- bound -------------------------------------------------------------------------------------------------------

def _config(directory: Path, canonical: Path, *, environment="permissions-beta-n1-test", mode=0o600, **changes):
    """A node config, written where a bound node keeps it. Invented ids; keys generated here, never written down."""
    durable = directory / "permissions-v2"
    durable.mkdir(mode=0o700, exist_ok=True)
    config = {"version": "topos-policy-node-config/v1",
              "identity": {"environment_id": environment, "node_id": "node-n1", "resource_id": "topos-n1",
                           "owner_id": "owner-n1"},
              "cp_issuer_id": "cp-n1", "frontend_client_id": "web-n1",
              "trusted_cp_keys": {"cp-key": secrets.token_hex(32)}, "node_signing_kid": "node-key",
              "node_signing_key_path": str(durable / "node.key"), "canonical_database_path": str(canonical),
              "ledger_path": str(durable / "ledger.db"), **changes}
    path = durable / "config.json"
    path.write_text(json.dumps(config))
    path.chmod(mode)
    return path


@pytest.fixture
def served(tmp_path, monkeypatch):
    """A database this node serves, in its own folder, with no config beside it yet."""
    canonical = tmp_path / "node" / "database.db"
    canonical.parent.mkdir()
    canonical.write_bytes(b"")
    monkeypatch.setattr(paths, "resolve_active_database", lambda *a, **k: SimpleNamespace(path=canonical))
    switches.forget_bound()
    return canonical


def test_a_node_with_no_config_is_not_bound_and_never_parses_anything(served, monkeypatch):
    monkeypatch.setattr(switches, "_refusal", lambda *a: pytest.fail("parsed a config that is not there"))
    assert switches.default_config_path() == served.parent / "permissions-v2" / "config.json"
    assert [switches.is_bound() for _ in range(3)] == [False] * 3


def test_a_config_beside_the_served_database_binds_and_a_bind_is_seen_without_a_restart(served, monkeypatch):
    assert switches.is_bound() is False
    path = _config(served.parent, served)                       # what N2 will write at the owner's first share
    assert switches.is_bound() is True                           # the next call, no restart and no forget
    calls = []
    real = switches._refusal
    monkeypatch.setattr(switches, "_refusal", lambda *a: calls.append(a) or real(*a))
    assert all(switches.is_bound() for _ in range(50)) and calls == []   # parsed once per version of the file
    path.unlink()
    assert switches.is_bound() is False
    _config(served.parent, served, cp_issuer_id="cp-n1-rewritten")   # a new version of the file
    assert switches.is_bound() is True and len(calls) == 1


@pytest.mark.parametrize("change", ["group_readable", "production_environment", "no_cp_key", "another_database",
                                    "relative_database", "not_json", "not_the_node_config"])
def test_a_config_that_would_not_load_does_not_bind(served, change, tmp_path):
    other = tmp_path / "other.db"
    other.write_bytes(b"")
    options = {"group_readable": {"mode": 0o640}, "production_environment": {"environment": "production"},
               "no_cp_key": {"trusted_cp_keys": {}}, "another_database": {"canonical_database_path": str(other)},
               "relative_database": {"canonical_database_path": "database.db"}}.get(change, {})
    path = _config(served.parent, served, **options)
    if change == "not_json":
        path.write_text("{")
    if change == "not_the_node_config":
        path.write_text(json.dumps({"version": "topos-policy-node-config/v1"}))
    assert switches.is_bound() is False


def test_an_explicit_config_path_is_where_the_node_looks(served, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    path = _config(elsewhere, served)
    assert switches.is_bound() is False                          # not beside the database
    monkeypatch.setenv(P + "CONFIG_PATH", str(path))
    assert switches.is_bound() is True
    monkeypatch.setenv(P + "CONFIG_PATH", "permissions-v2/config.json")
    assert switches.is_bound() is False                          # relative: refused, as 1.4.4 refused it
    _config(served.parent, served)
    monkeypatch.setenv(P + "CONFIG_PATH", str(tmp_path / "missing.json"))
    assert switches.is_bound() is False                          # the named file wins over the one beside the db


def test_the_master_switch_set_off_unbinds_the_node(served, monkeypatch, tmp_path):
    _config(served.parent, served)
    assert switches.is_bound() is True
    for off in ("false", "0", "off", "garbage"):
        monkeypatch.setenv(P + "ENABLED", off)
        assert switches.is_bound() is False
        for name, expected in V144.items():
            if name not in (P + "CONFIG_PATH", P + "INGEST_SNAPSHOT_ROOT", P + "ENABLED"):
                assert switches.value(name) == expected, (off, name)
        assert _gate(runtime_module.get_runtime) == "permissions_v2_disabled"


def test_a_change_of_the_served_database_is_seen_at_once(served, tmp_path, monkeypatch):
    """Where to look is remembered for a moment, but against everything it is derived from: a resolver or a
    settings path that changes with no environment change is seen at the next call, with no forget."""
    _config(served.parent, served)
    assert switches.is_bound() is True
    other = tmp_path / "other-topos" / "database.db"
    other.parent.mkdir()
    other.write_bytes(b"")
    monkeypatch.setattr(paths, "resolve_active_database", lambda *a, **k: SimpleNamespace(path=other))
    assert switches.is_bound() is False and switches.default_config_path() == other.parent / "permissions-v2" / \
        "config.json"
    monkeypatch.setattr(paths, "resolve_active_database", lambda *a, **k: SimpleNamespace(path=served))
    assert switches.is_bound() is True
    from topos.config.settings import settings
    monkeypatch.setattr(paths, "resolve_active_database", REAL_RESOLVE)      # the node's own resolver again
    monkeypatch.setattr(settings, "topos_database_path", str(served), raising=False)
    assert switches.is_bound() is True
    monkeypatch.setattr(settings, "topos_database_path", str(other), raising=False)   # settings only, env as it was
    assert switches.is_bound() is False


def test_a_node_serving_no_database_is_not_bound(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "resolve_active_database", lambda *a, **k: SimpleNamespace(path=None))
    switches.forget_bound()
    assert switches.default_config_path() is None and switches.is_bound() is False


# --- the two nodes D5 is about -----------------------------------------------------------------------------------

def test_an_unbound_node_with_an_empty_environment_is_1_4_4(served, monkeypatch, tmp_path):
    """Nothing new starts and nothing new is served: every switch reads as 1.4.4 read it unset."""
    from topos.engine import registration
    from topos.permissions_v2 import refresh_loop
    assert switches.is_bound() is False
    for name, expected in V144.items():
        assert observe(name, monkeypatch, tmp_path) == expected, name
        for dependency in switches.BY_NAME:
            monkeypatch.delenv(dependency, raising=False)
    assert enabled_tables() == ("conversation_messages", "ai_chat_messages")
    assert registration._search_batch_version() == 0
    assert RefreshSettings.from_env().enabled is False
    assert refresh_loop.start_at_startup(delay=0) is False      # no thread
    assert _gate(runtime_module.get_runtime) == "permissions_v2_disabled"


@pytest.fixture
def bound_node(served):
    """A bound node: its private config beside the database it serves, and an environment with no switch in it."""
    _config(served.parent, served)
    assert not any(name in os.environ for name in switches.BY_NAME)
    return served


def test_a_bound_node_with_an_empty_environment_has_d5s_defaults(bound_node, monkeypatch, tmp_path):
    from topos.engine import registration
    assert switches.is_bound() is True
    for name, expected in BOUND.items():
        if name in (P + "CONFIG_PATH",):
            continue
        assert observe(name, monkeypatch, tmp_path) == expected, name
        for dependency in switches.BY_NAME:
            monkeypatch.delenv(dependency, raising=False)
    # search and its batch form, and the heartbeat says so
    assert search_transport._enabled() and search_transport._batch_enabled()
    monkeypatch.setattr(registration, "ollama_is_reachable", lambda: False)
    assert registration.build_engine_capabilities()["permissions_v2_search_batch_version"] == 1
    # the refresh loop, with interests and their second labels, and no derived facts
    settings = RefreshSettings.from_env()
    assert settings.enabled and settings.restore and settings.catchup and settings.interests and settings.relabels
    assert settings.facts is False
    # the six kinds: messages, AI chats and journal entries are families; interests; goals (the journal's goal
    # field; a stated goal needs no switch); relationships need the owner's confirmed self
    assert enabled_tables() == ("conversation_messages", "ai_chat_messages", "journal_entries")
    assert interest_index.enabled() and journal_goal_field.enabled()
    assert switches.on(switches.IDENTITY_ATTESTATIONS)
    # facts and entailment off; experiment-, shadow- and lab-only off
    assert not inferred_facts.enabled() and not permitted_derivation.enabled()
    assert not switches.on(switches.PROJECTION_REVIEWS)
    assert not entailment_grounding.enabled() and not entailment_grounding.model_judge_enabled()
    assert not entailment_grounding.sentence_scoped_reporting()
    assert not search_timing.enabled()


def test_a_bound_node_loads_its_runtime_and_serves_search_with_no_switch_set(configured, monkeypatch):
    """The real runtime, from the config beside the database it serves, with ENABLED and CONFIG_PATH unset."""
    config, path, fixture = configured
    canonical = fixture[0].canonical_database
    assert path == canonical.parent / "permissions-v2" / "config.json"      # where a bound node keeps it
    monkeypatch.setattr(paths, "resolve_active_database", lambda *a, **k: SimpleNamespace(path=canonical))
    monkeypatch.setattr(runtime_module, "_runtime", None)
    switches.forget_bound()
    assert switches.is_bound() is True
    runtime = runtime_module.get_runtime()
    try:
        assert runtime.config_path == path.resolve()
        index = runtime.message_search_index()            # the search door's own accessor
        assert index is runtime.message_search_index() and runtime.message_search() is not None
        assert RefreshSettings.from_env().enabled              # the loop is not started here: it calls the model
        assert switches.snapshot_root(canonical) == str(canonical.parent / "permissions-v2" / "ingest-snapshots")
    finally:
        runtime.close()
        monkeypatch.setattr(runtime_module, "_runtime", None)


@pytest.mark.asyncio
async def test_a_bound_node_with_an_empty_environment_answers_a_signed_search_at_the_door(tmp_path, monkeypatch):
    """The search door end to end: a recipient's signed p2c-v3 search through the relay, with no switch in the env."""
    from tests.permissions_v2 import direct_search_twins as dst
    from tests.permissions_v2.test_message_search_refusals import PAYLOAD, relay_message, signed
    node = dst.build(tmp_path / "v3-bound", members=6, hidden_facts=0, seed=9)
    canonical = node.corpus.path
    _config(canonical.parent, canonical)
    monkeypatch.setattr(paths, "resolve_active_database", lambda *a, **k: SimpleNamespace(path=canonical))
    switches.forget_bound()
    # Binding turns the bound defaults on (the other kinds), which are part of what an index is built under:
    # the share's index is rebuilt once bound, as the refresh loop does on a real node.
    assert node.rebuild() == {node.search_raw["binding"]["grant_id"]: "ready"}
    message = relay_message(node, signed(node, request_id="n1-bound"), PAYLOAD, monkeypatch, request_id="n1-bound")
    monkeypatch.delenv(search_transport.FLAG)              # relay_message sets it; a bound node needs no such line
    assert not any(name in os.environ for name in switches.BY_NAME) and switches.is_bound()
    socket = Socket()
    await search_transport.dispatch_message_search(socket, message)
    [frame] = [json.loads(value) for value in socket.sent]
    assert frame["status"] == "ok" and frame["id"] == "n1-bound"
    assert set(frame["payload"]) == {"result", "output"}
    message = relay_message(node, signed(node, request_id="n1-off"), PAYLOAD, monkeypatch, request_id="n1-off")
    monkeypatch.setenv(search_transport.FLAG, "false")      # and the old name still turns it off
    socket = Socket()
    await search_transport.dispatch_message_search(socket, message)
    assert [json.loads(value)["status"] for value in socket.sent] == ["error"]


from tests.permissions_v2.test_entity_boundary_search import node  # noqa: E402,F401 -- the door test's node
from tests.permissions_v2.test_node_protocol import protocol  # noqa: E402,F401
from tests.permissions_v2.test_protocol_runtime import configured  # noqa: E402,F401


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_nr179_background_hold_is_on_bound_or_not_and_off_is_one_environment_line(bound, state, monkeypatch):
    """NR179 G1: on with nothing set (owner decision D2), read without an `is_bound()` stat; 1.5.9's behaviour is one
    environment line."""
    state(bound)
    name = P + "ANSWER_HOLDS_BACKGROUND"
    item = switches.lookup(name)
    assert item.unbound == item.bound == V179[name] is True
    assert switches.value(name) is True
    monkeypatch.setenv(name, "false")
    assert switches.value(name) is False


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_nr179_judge_reserve_is_eight_bound_or_not_and_a_number_is_one_environment_line(bound, state, monkeypatch):
    """NR179 G2: 8 s with nothing set (owner decision D1), read without an `is_bound()` stat; other seconds, or 0 for
    1.5.9's no reserve, when set."""
    state(bound)
    name = P + "ANSWER_JUDGE_RESERVE_SECONDS"
    item = switches.lookup(name)
    assert item.kind == "int" and item.floor == 0
    assert item.unbound == item.bound == V179[name] == 8
    assert switches.number(name) == 8
    monkeypatch.setenv(name, "20")
    assert switches.number(name) == 20
    monkeypatch.setenv(name, "0")
    assert switches.number(name) == 0                                    # 1.5.9: no reserve
    monkeypatch.setenv(name, "twenty")
    assert switches.number(name) == 8                                    # unreadable: the default


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound"])
def test_the_nr187_sweep_interest_verdict_is_off_bound_or_not_and_on_is_one_environment_line(bound, state, monkeypatch):
    """NR187: off with nothing set, read without an `is_bound()` stat; on is one environment line."""
    state(bound)
    name = P + "SWEEP_INTEREST_VERDICT"
    item = switches.lookup(name)
    assert item.unbound == item.bound == V187[name] is False
    assert switches.on(name) is False
    monkeypatch.setenv(name, "true")
    assert switches.on(name) is True
    every = P + "SWEEP_INTEREST_VERDICT_FULL_EVERY"
    assert switches.lookup(every).unbound == switches.lookup(every).bound == V187[every] == 30
    assert switches.number(every) == 30
