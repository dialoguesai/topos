# Response-quality change log

Run the full [paired regression gate](response-quality-regression.md) for every
response-quality change. It appends per-family before/after results here and saves
individual test outcomes in `response-quality-runs/`.

Record changes to retrieval, query interpretation, ranking, prompts, evidence filtering,
fallbacks, caching, and model configuration here. This is a cross-component record:
include web and control-plane changes even when the entry lives in the node repo.
Do not include private message bodies, identifiers, credentials, or raw personal data.

## How to use this log

Add an entry with the implementation, then append dated verification or regression
updates. Preserve the original hypothesis and failed checks. Distinguish implemented,
locally loaded, live verified, and released; a passing example is not a general quality
improvement. Record the actual model and dataset selection when testing live.

For each change, test the original failure, paraphrases, contrasting questions that
must retain their behavior, and adjacent query families. Compare evidence quality
separately from answer quality: correct dataset, source type, identity, event dates,
coverage, citations, uncertainty, and latency. Record losses as well as gains.

Use a fixed, privacy-safe fixture set for before/after comparisons and keep the
model/configuration constant when isolating a code change. Live data can change
during a run, so record that separately. Do not infer a regression from different
data or models, and do not call a single-example improvement a release gate. Link
the commit/PR after one exists; local uncommitted entries must say so.

## Methods currently involved

| Method | Purpose | Regression risk to check |
| --- | --- | --- |
| Intent/phrase detection | Choose date, participant, or general retrieval behavior | Equivalent wording takes different paths; overbroad matches route unrelated questions |
| Canonical lookups and dataset/source constraints | Ground identity and retrieve the requested records | Missing contact metadata produces unresolved results; wrong scope can hide or mix evidence |
| Semantic retrieval, fusion, recency and result caps | Find and prioritize relevant evidence | Old but similar records crowd out relevant events; weights trade relevance against recency |
| Prompt and citation guidance | Tell synthesis how to use evidence and express limits | More instructions can compete; unsupported negative claims can survive |
| Deterministic fallback/receipt handling | Preserve explicit outcomes when synthesis cannot answer | Narrow fallbacks may suppress useful synthesis if triggered too broadly |
| Cache policy | Reuse work without stale answers | Cached failures survive fixes/imports; bypassing cache adds latency |
| Regression fixtures and live checks | Verify behavior at each layer | Narrow fixtures do not establish broad quality or live deployment correctness |

These are application changes, not model training. No model change was made in the
entries below. Whether the configured model itself contributes requires controlled
comparisons; it is not established by these incidents.

## RQ-2026-10-26-01 — Latest text exchange used mentions and AI conversations

- **Recorded:** 2026-10-26. **Status:** implemented in local node/web checkouts;
  isolated installed-node patch loaded. Live selected-dataset/text-only lookup
  verified (see dated updates); no release claimed.
- **Failure:** A request for the latest text exchange with a named person returned
  an old message mentioning that person, mixed with AI conversation sources.
- **Root cause:** Semantic relevance did not establish participant identity or
  chronological completeness. The home-chat dataset selection also needed to be
  carried through explicitly rather than falling back to the node default.
- **Method:** Narrow deterministic participant lookup, dataset/source restrictions,
  event-time ordering, explicit result receipts, citation/fallback handling, and
  cache freshness. No contact identity inferred or written.
- **Exact behavior:** Carry selected dataset from home chat to retrieval. Resolve
  exact contact name or identifier within that dataset; join the conversation roster
  on dataset, source and conversation. Sort dated messages by parsed event time
  before limiting results. Exclude AI sources. Return identity_unresolved,
  identity_ambiguous, dataset_required or no_dated_messages when applicable.
  Preserve unresolved identity through web insufficient-evidence exits and ask for
  an identifier instead of citing an unrelated mention. Group conversations remain
  possible and must not be described as proven direct exchanges.
- **Files:** node `topos/query/latest_exchange.py`, `retrieval.py`, `types.py`,
  `pipeline.py`, `game_layer.py`, `topos/core/handlers/query.py`,
  `topos/protocol/query_field_contract.json`; web
  `next/features/home/runHomeChatTurn.ts`, `next/lib/mcp/homeChatAgent.ts`,
  `next/lib/mcp/conversationCitations.ts`.
- **Evidence:** Selected the selected personal dataset contains contacts without display names. A named
  contact exists in another dataset; using that identity would be incorrect.
  Read-only installed retrieval returned unresolved identity, zero summaries and no
  AI evidence for the selected dataset, with zero database changes.
- **Checks:** Node retrieval/cache/source URL selection: 19 passed; query-field and
  retrieval-text contracts: 45 passed, 1 skipped. Web citation/agent/tool election:
  121 passed; source URLs: 5 passed; engine scope: 9 passed. Cases include mentions
  versus participants, timezone ordering, ambiguous names, exact identifiers,
  missing identity, dataset isolation and unresolved web output.
- **Limits:** These are targeted checks, not a broad quality benchmark. Live UI
  regeneration initially hit node-connectivity/session failures; not counted as a
  successful end-to-end check. Full web typecheck has generated settings/lab route
  errors. Repository-map check references an absent minimizer.py.
- **Rollback:** Revert this entry's hunks across node/web together; preserve other
  uncommitted work. Installed-runtime pre-patch files are locally backed up under
  `/tmp/topos-latest-exchange-backup-1793039162` (temporary, not release artifacts).
  No migration or personal-data modification was part of this fix.
- **Live update, 2026-10-26 14:10 America/Chicago:** The real home-chat tool trace
  confirmed the selected the selected personal dataset dataset and a resolved participant lookup,
  latest record `[private record ID omitted]`, a verified event time. During this session the
  selected dataset's named-contact count changed from zero to 135, including the
  requested person. This work did not write those contacts. The previously expected
  unresolved result is therefore no longer the correct live outcome; it remains
  tested against missing-identity fixtures. Do not erase the earlier observation.
  The live run also exposed an unnecessary AI-conversation enrichment call; see
  RQ-2026-10-26-03. Dataset/identity lookup verified; exclusion was not yet green.

## RQ-2026-10-26-02 — Everyday yesterday recap missed the strict date path

- **Recorded:** 2026-10-26. **Status:** implemented and loaded locally; live answer
  verification pending.
- **Failure:** “What was I doing yesterday?” returned one incoming text and claimed
  no browsing or work activity, despite stored activity for that day.
- **Root cause:** The date parser correctly selected October 25 in America/Chicago.
  The event-recall phrase detector recognized “been up to” and “did I do” but not
  “was I doing.” Without the strict event window, old semantic hits filled capped
  result sets. Later filtering removed them, leaving too little evidence. Synthesis
  converted inadequate retrieval into unsupported absence claims.
- **Method:** Extend intent recognition and bypass stale recap cache results.
  This is a targeted phrase-detector repair, not a complete intent redesign.
- **Exact change:** Add “was/am I doing/up to” and “have I been doing” to
  `topos/query/planner.py:is_dated_activity_query`; use that detector alongside
  latest-text detection to make owner memory hits run a live query in `pipeline.py`.
- **Evidence:** Read-only counts in the selected dataset for the local-day interval
  found 21 text rows, 209 browser-event/visit rows, and 512 AI/coding-session message
  rows; the browser categories may overlap. No calendar rows were found. Saved
  query artifacts contained the correct requested window but many out-of-window
  semantic results. This establishes a retrieval defect, not model degradation.
- **Checks:** New paraphrase, strict-window forwarding and cache-refresh tests in
  `tests/query/test_activity_recap_recency.py` and
  `tests/query/test_query_multi_turn_cache.py`. Targeted date tests passed; cache
  suite: 8 passed. The wider activity-recap file had 17 passes and one failure
  (`test_empty_window_is_no_match_when_source_history_exists`: engine_failed versus
  no_match); baseline attribution still needs verification. Do not call this suite green.
- **Contrasting behavior:** A question about what another person said about an
  interview must not become an owner activity recap. Identity lookup, latest-text
  lookup, aggregate questions and undated questions need continuing regression coverage.
- **Risks:** More live queries increase latency. Phrase matching remains brittle;
  additional wording can still miss the path. No broad ranking, prompt, model, or
  empty-evidence semantics change is claimed here.
- **Live configuration:** Ollama `smtek/Qwen3.8-27B:IQ2_M`, selected the selected personal dataset.
- **Rollback:** Revert the detector additions and recap-only cache bypass together.
  Installed planner/pipeline originals are under
  `/tmp/topos-yesterday-retrieval-backup-1793041393`. Keep the earlier latest-text
  changes. Runtime patches are temporary and must be carried into a normal release.
- **Verification update, 2026-10-26:** Combined latest-exchange, query-cache and
  activity-recap suite: 34 passed, 1 failed. Re-running the failing fixture with the
  HEAD version of the phrase detector still fails identically. The detector change
  did not introduce that failure; the broader suite remains non-green.
- **Live update, 2026-10-26 14:19 America/Chicago:** Regenerated home-chat response
  now includes work/research, browsing and social activity. Activity tool trace
  explicitly reports October 25 00:00–23:59:59 at -05:00 and in-window browser
  evidence; the Sources panel contains 21 records. The earlier false no-browsing/
  no-work statements are gone. Elapsed UI time: 6m 27s, versus 2m 24s in the original
  screenshot; synthesis prompt grew from 28,061 to 64,833 characters. This is not a
  controlled latency benchmark. Inline citations remain absent and the answer's
  detailed time-of-day assignments have not been individually audited. Retrieval
  improvement verified; overall answer quality and latency are not declared solved.

## RQ-2026-10-26-03 — Summary fallback queried AI chats after a text lookup

- **Recorded:** 2026-10-26. **Status:** implemented locally; clean live recheck passed
  for dataset/source routing (see below); no release claimed.
- **Failure:** Live the requested contact regeneration returned a correct participant receipt,
  then issued a second query to `ai_conversations:read` despite the text-only ask.
- **Root cause:** `needsSummaryEnrichment` recognizes “summary” as a topic question.
  When the outer response omits access_mode, it can treat a completed lookup as
  needing extra summary evidence. It did not recognize the explicit lookup receipt.
- **Method/change:** In web `next/lib/mcp/homeChatOrchestration.ts`, a
  `latest_exchange` receipt suppresses AI summary enrichment. Both resolved and
  unresolved participant outcomes are final for this fallback. No broad change to
  topic enrichment or source permissions.
- **Checks:** Added resolved/unresolved/ambiguous receipt cases with omitted outer
  mode, plus a contrasting topic-inference question that still needs enrichment.
  Orchestration, tool-election and citation suites: 70 passed.
- **Risk:** Future receipt statuses must continue to communicate what is unresolved;
  a fallback must not manufacture identity evidence. This guard addresses this
  enrichment path; it is not a claim that every routing path honors exclusions.
- **Rollback:** Revert the receipt check/import and its tests. Retain the participant
  lookup and selected-dataset propagation from RQ-2026-10-26-01.
- **Hypothesis correction, 2026-10-26 14:14 America/Chicago:** An agent integration
  test that asserted the actual queried scopes still failed after the fallback
  guard. The initial explanation above was insufficient: initial keyword routing
  also matched the negated phrase “not AI conversations” and queued that scope.
  Added `excludesAiConversations` in `scopeRoutingRules.ts`, applied after routing
  in `scopeQueryRouter.ts` and before summary enrichment. It handles explicit
  not/no/without/exclude/excluding AI chats/conversations. This is a bounded
  exclusion parser, not general natural-language negation understanding.
- **Updated checks:** 184 passed across scope routing, query router, orchestration,
  tool election and citations. Added exclusion paraphrases, positive mixed-source
  requests, “not only AI conversations,” and an actual-dispatch assertion that
  the unresolved text lookup calls only messages:read with the selected dataset.
  The earlier 70-test pass did not establish this behavior.
- **Updated rollback scope:** Include the exclusion helper, router filter and new
  router/dispatch tests alongside the fallback guard. All changes remain local
  and uncommitted; no release is claimed.
- **Live update, 2026-10-26 14:20 America/Chicago:** A clean home chat queried only
  messages:read (2.8s retrieval). Its receipt names the selected the selected personal dataset dataset,
  resolved identity, eight iMessage records and the correct latest stored record.
  The Sources panel contains Messages only, with no AI chats. The final answer
  summarizes the latest stored exchange and names its record. Elapsed UI time: 3m 18s
  (overlapped a recap generation on the same runtime; not a standalone benchmark).
  Missing identity remains covered by fixtures, but cannot honestly be asserted
  for the now-populated live contact. Inline source appears as plain record text
  rather than a clickable citation: still open. Proof screenshots are local at
  a local-only screenshot and a second local-only screenshot;
  they contain private data and are not checked into this repository.
- **Final static check:** TypeScript reports the same 12 generated `.next` references
  to removed settings/permissions/lab routes; no diagnostics in changed files.

## Entry template

### RQ-YYYY-MM-DD-NN — Observable symptom

- Recorded / implemented / loaded / live-verified / released timestamps (with zone):
- Status and linked commit/PR when available:
- Failing question family and expected behavior:
- Observed root cause; hypothesis or proven:
- Method category and exact files/behavior changed:
- Dataset/source/model/configuration and cache conditions:
- Before/after evidence and answer assessment:
- Original case, paraphrases, negative controls, adjacent-family results:
- Latency and known regressions / unresolved checks:
- Rollback scope and interactions with other changes:
- Follow-up observations (append dates; preserve previous findings):

### Regression gate — RQ-2026-10-26-04 — before

- Recorded (UTC): 2026-10-26T21:05:19.773395+00:00
- Note: Initial broad gate on the current dirty checkouts; infrastructure baseline, not a pre-fix baseline for the earlier retrieval changes.
- Report: [machine-readable results](response-quality-runs/20261026T210519773395Z-RQ-2026-10-26-04-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 25 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 51 pass / 1 fail / 0 skip | pending |
| routing_and_source_exclusions | 140 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 103 pass / 0 fail / 0 skip | pending |

### Regression gate — RQ-2026-10-26-04 — after

- Recorded (UTC): 2026-10-26T21:07:13.103299+00:00
- Note: Gate validation with unchanged application behavior: verify stable cross-family results and that the existing failure remains blocking. This does not measure improvement from earlier fixes.
- Report: [machine-readable results](response-quality-runs/20261026T210713103299Z-RQ-2026-10-26-04-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 25 pass / 0 fail / 0 skip | 25 pass / 0 fail / 0 skip |
| dates_and_recency | 51 pass / 1 fail / 0 skip | 51 pass / 1 fail / 0 skip |
| routing_and_source_exclusions | 140 pass / 0 fail / 0 skip | 140 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | 74 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 103 pass / 0 fail / 0 skip | 103 pass / 0 fail / 0 skip |

- Fixed: 0; regressed: 0; missing: 0; added: 0; remaining non-passes: 1.

### Regression gate — RQ-2026-10-26-05 — before

- Recorded (UTC): 2026-10-26T21:17:28.022987+00:00
- Note: Current-main integration baseline before investigating the empty-window failure; includes ported retrieval changes and the coordinator’s stable web snapshot.
- Report: [machine-readable results](response-quality-runs/20261026T211728022987Z-RQ-2026-10-26-05-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 25 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 51 pass / 1 fail / 0 skip | pending |
| routing_and_source_exclusions | 140 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 103 pass / 0 fail / 0 skip | pending |

## RQ-2026-10-26-05 — Current-main integration and deterministic empty-search fixtures

- Retrieval and regression tooling were ported onto current schema90 main, preserving
  current caller policy and concurrent viewer changes. No runtime restart or release
  was performed by this task.
- The initial integrated baseline overlapped another task's privacy-fixture edits.
  Its results are retained but must not be used as an attributable before/after pair.
- Investigation showed that the empty-window fixture mocked summary retrieval but
  let semantic retrieval initialize a real model. Model-loader failure correctly
  produced engine_failed. A deterministic fake vector service now returns either
  a healthy empty result (no_match) or an injected exception (engine_failed).
  Production error classification was not weakened or changed.
- The runner now sets HF_HUB_OFFLINE and TRANSFORMERS_OFFLINE and rejects catalog/test
  files changed during execution. This repairs an earlier inaccurate offline claim:
  previous runs could attempt Hugging Face metadata requests on an uncached runtime.
- Public copies use synthetic contacts and identifiers. Private local live details
  are omitted; these redactions do not turn mutable live data into a frozen benchmark.
- Fixture inventory and runtime policy changed. Comparisons to the old baseline must
  report NOT_COMPARABLE, followed by a fresh frozen before/after verification pair.

### Regression gate — RQ-2026-10-26-05 — after

- Recorded (UTC): 2026-10-26T21:21:06.950312+00:00
- Note: Fixture and offline-policy correction: expected NOT_COMPARABLE against overlapping old baseline; do not count this as a measured product improvement.
- Report: [machine-readable results](response-quality-runs/20261026T212106950312Z-RQ-2026-10-26-05-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **NOT_COMPARABLE**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 25 pass / 0 fail / 0 skip | 25 pass / 0 fail / 0 skip |
| dates_and_recency | 51 pass / 1 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 140 pass / 0 fail / 0 skip | 140 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | 74 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 103 pass / 0 fail / 0 skip | 103 pass / 0 fail / 0 skip |

- Fixed: 0; regressed: 0; missing: 1; added: 2; remaining non-passes: 0.
- reasons: `fixture_hash changed`
- reasons: `toolchain changed`
- reasons: `runtime_policy changed`
- reasons: `test inventory changed`
- missing: `node::tests/query/test_activity_recap_recency.py::tests.query.test_activity_recap_recency::test_empty_window_is_no_match_when_source_history_exists`

### Regression gate — RQ-2026-10-26-06 — before

- Recorded (UTC): 2026-10-26T21:23:32.346443+00:00
- Note: Frozen integrated schema90 node/web verification after fixture and offline-policy repair; establishes a new comparable baseline, not a pre-fix product benchmark.
- Report: [machine-readable results](response-quality-runs/20261026T212332346443Z-RQ-2026-10-26-06-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 25 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 53 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 140 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 103 pass / 0 fail / 0 skip | pending |

### Regression gate — RQ-2026-10-26-06 — after

- Recorded (UTC): 2026-10-26T21:23:58.145552+00:00
- Note: Frozen integrated repeat: all question families checked against the same fixture inventory and runtime policy. This confirms the gate and integrated contracts, not pre-fix live response improvement.
- Report: [machine-readable results](response-quality-runs/20261026T212358145552Z-RQ-2026-10-26-06-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 25 pass / 0 fail / 0 skip | 25 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 140 pass / 0 fail / 0 skip | 140 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | 74 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 103 pass / 0 fail / 0 skip | 103 pass / 0 fail / 0 skip |

- Fixed: 0; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.

### Regression gate — RQ-2026-10-26-07 — before

- Recorded (UTC): 2026-10-26T21:28:08.514273+00:00
- Note: Final 1.5.28 candidate with remaining cache fixture anonymized; repeated contract validation, not a pre-fix product-quality benchmark.
- Report: [machine-readable results](response-quality-runs/20261026T212808514273Z-RQ-2026-10-26-07-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 25 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 53 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 140 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 103 pass / 0 fail / 0 skip | pending |

### Regression gate — RQ-2026-10-26-07 — after

- Recorded (UTC): 2026-10-26T21:44:04.651611+00:00
- Note: Final integrated 1.5.28 contract validation after anonymizing the remaining cache fixture. No pre-fix model quality baseline was captured.
- Report: [machine-readable results](response-quality-runs/20261026T214404651611Z-RQ-2026-10-26-07-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 25 pass / 0 fail / 0 skip | 25 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 140 pass / 0 fail / 0 skip | 140 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | 74 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 103 pass / 0 fail / 0 skip | 103 pass / 0 fail / 0 skip |

- Fixed: 0; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.

### Regression gate — RQ-2026-11-01-verification-deadline — before

- Recorded (UTC): 2026-11-01T19:05:06.484463+00:00
- Note: Published 1.5.36 production behavior restored after exploratory focused checks; new budget helper is present but not wired into production, with frozen regression fixtures. Capture pre-fix deadline and cancellation failures without live calls.
- Report: [machine-readable results](response-quality-runs/20261101T190506484463Z-RQ-2026-11-01-verification-deadline-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 53 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 103 pass / 2 fail / 0 skip | pending |

### Regression gate — RQ-2026-11-01-verification-deadline — after

- Recorded (UTC): 2026-11-01T19:05:56.143355+00:00
- Note: One monotonic verification budget bounds local and remote compute, cancels provider transport on expiry/disconnect, prevents late heuristic success, and retains honest Engine worker ownership. Fake socket and admission regressions passed separately; no live capacity claim.
- Report: [machine-readable results](response-quality-runs/20261101T190556143355Z-RQ-2026-11-01-verification-deadline-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | 145 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | 74 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 103 pass / 2 fail / 0 skip | 105 pass / 0 fail / 0 skip |

- Fixed: 2; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.
- fixes: `node::tests/query/test_verification_deadline.py::tests.query.test_verification_deadline::test_cancelled_handler_signals_its_worker`
- fixes: `node::tests/query/test_verification_deadline.py::tests.query.test_verification_deadline::test_expiry_is_unavailable_not_a_heuristic_success_and_worker_finishes`

### Regression gate — RQ-2026-11-01-sharing-recovery — before

- Recorded (UTC): 2026-11-01T18:57:01.154126+00:00
- Note: Frozen sharing deadline failures before implementation; no live generation authorized
- Report: [machine-readable results](response-quality-runs/20261101T185701154126Z-RQ-2026-11-01-sharing-recovery-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 53 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 140 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 103 pass / 6 fail / 0 skip | pending |

### Regression gate — RQ-2026-11-01-sharing-recovery — before

- Recorded (UTC): 2026-11-01T18:58:00.205979+00:00
- Note: Corrected baseline: Python 3.12 and explicit synthetic transport judge marker; earlier report retained, not comparable
- Report: [machine-readable results](response-quality-runs/20261101T185800205979Z-RQ-2026-11-01-sharing-recovery-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 53 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 140 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 103 pass / 6 fail / 0 skip | pending |

### Regression gate — RQ-2026-11-01-sharing-recovery — after

- Recorded (UTC): 2026-11-01T18:58:37.294168+00:00
- Note: Sharing verification and response share a cancellable wall-clock cap; provider judge errors stop subsequent calls; no live-model claim
- Report: [machine-readable results](response-quality-runs/20261101T185837294168Z-RQ-2026-11-01-sharing-recovery-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 140 pass / 0 fail / 0 skip | 140 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | 74 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 103 pass / 6 fail / 0 skip | 109 pass / 0 fail / 0 skip |

- Fixed: 6; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_deadline_cancels_inflight_closes_and_next_call_recovers[post-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_deadline_cancels_inflight_closes_and_next_call_recovers[post-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_deadline_cancels_inflight_closes_and_next_call_recovers[verify-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_deadline_cancels_inflight_closes_and_next_call_recovers[verify-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_expired_call_never_opens_transport[False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_expired_call_never_opens_transport[True]`

### RQ-2026-11-01-sharing-recovery — bounded grant-backed writer/judge lifecycle

Scope: Clark's grant-backed owner-compute `with_sources` answer path on published
1.5.36 (`4e2ac2167b0e18e37c5dc70a082525eaeb094c37`), not generic developer calls.
No grant, node, model residency, remote compute routing, database boundary or live
traffic was changed. This patch has not been deployed or merged.

Evidence: supplied `topos-benchmarks/results/expedited-baseline-1536-20261101`,
`focused-stress-1536-20261101-v2`, and `recovery-probes-1536-20261101` requests and
counts-only node receipts: baseline 4/4 answered; stress 2/7 answered, with one
deadline, one all_sentences_dropped, two model_error and one ask 429. Isolated
recovery ended model_error in 107.87 seconds (105 seconds between job start/end).
The preceding model observation listed a different resident model. This supports
investigating cold/model-switch latency, but does NOT establish its cause.
Model_error collapses HTTP errors, incomplete responses and other exceptions;
receipt sentence counts are zero when checked is absent, not proof the writer
never produced text. No raw owner text or private logs were copied into this change.

Code-level causes reproduced: writer/judge verification had an independent 25s
HTTP timeout before the 100s/60s generation read timeout; HTTP inactivity timeouts
are not overall deadlines. Expired calls still verified and posted with a forced
minimum one-second allowance. Separately, a judge model_error became False and
could trigger another provider call for every surviving sentence, obscuring
provider failure as quality rejection. The stress quality-filter case includes
four relevance drops, one support drop and three unjudged sentences; it cannot be
reclassified wholesale as provider failure. The ask 429 remains admission control.

Method: keep the existing 100s writer / 60s judge ceilings, but bound verification
and generation together with cancellable asyncio timeouts and close the client
on cancellation. Refuse expired work before opening transport. A judge
model_error now follows the existing judge_unavailable path and stops the phase;
a completed negative or malformed verdict still fails closed under existing
quality checks. No fallback, retry, ask resubmission, model pull/unload or routing
change. Existing kept-question deferral rules are unchanged (both provider error
categories already used the costly-deferral policy).

Affected families: all permissioned generated answers and sentence verification;
retrieval, prompts, permission filters, model/digest checks and release authority
rechecks are unchanged. Provider failure may now withhold an entire answer whose
earlier sentences passed, rather than continuing calls and returning a partial
answer. This is deliberate fail-closed behavior.

Verification: new tests were added before implementation. The first baseline
(`20261101T185701154126Z`) is retained but superseded: the workspace venv was Python
3.10 and the judge fixture lacked its explicit real-body/fake-transport marker.
Production code was restored before the corrected baseline. The comparable pair
is `20261101T185800205979Z` before (657 pass, 6 fail, 0 skip) and
`20261101T185837294168Z` after (663 pass, 0 fail, 0 skip), across all ten catalog
families, zero runner errors, identical catalog/fixtures/toolchain. Reports above
retain the full paths and hashes. The two service-level provider-error regressions
also failed before implementation. Tests exercise expired admission, cancellation
during verification/response, client closure, a fresh successful independent call,
and stopping after the first provider error; they do not prove server-side work
stops on client disconnect.

Real-model companion baseline and after result: unavailable/not run. This sprint
explicitly prohibits live generation, and this 1.5.36 checkout has neither
`docs/response-quality-live.md` nor `scripts/run_response_quality_live.py`.
Synthetic transport checks are not live-model recovery, answer-quality or latency
proof. Full live validation remains outstanding; no release readiness is claimed.
No Rig D was run. Rollback scope: revert this commit's sharing lifecycle changes,
associated tests/catalog entry and documentation; no database migration or runtime
configuration rollback is required.

Focused after-change validation: 230 passed in 43.20s across
`test_shared_model_recovery.py`, `test_answer_quality_aq158.py`,
`test_nr179_judge_reserve.py`, `test_answer_release.py`, and
`test_kept_answers_off1.py`. The run emitted 1,620 warnings (including existing
SQLite datetime-adapter deprecations), with no failures or skips. `git diff
--check` passed. Test durations are synthetic runtime, not user answer latency.

### Regression gate — RQ-2026-11-01-sharing-diagnostics — before

- Recorded (UTC): 2026-11-01T19:07:02.677870+00:00
- Note: Frozen diagnostic redaction and classification tests before implementation; no live generation
- Report: [machine-readable results](response-quality-runs/20261101T190702677870Z-RQ-2026-11-01-sharing-diagnostics-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 53 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 140 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 109 pass / 30 fail / 0 skip | pending |

### Regression gate — RQ-2026-11-01-sharing-diagnostics — after

- Recorded (UTC): 2026-11-01T19:08:13.500152+00:00
- Note: Fixed-field node diagnostics classify writer/judge phase failures without content; cancellation preserved; live cause remains unknown
- Report: [machine-readable results](response-quality-runs/20261101T190813500152Z-RQ-2026-11-01-sharing-diagnostics-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 140 pass / 0 fail / 0 skip | 140 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | 74 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 109 pass / 30 fail / 0 skip | 139 pass / 0 fail / 0 skip |

- Fixed: 30; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_diagnostics_preserve_cancellation[generation-False-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_diagnostics_preserve_cancellation[generation-False-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_diagnostics_preserve_cancellation[generation-True-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_diagnostics_preserve_cancellation[generation-True-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_diagnostics_preserve_cancellation[verification-False-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_diagnostics_preserve_cancellation[verification-False-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_diagnostics_preserve_cancellation[verification-True-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_diagnostics_preserve_cancellation[verification-True-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_judge_negative_verdict_is_not_provider_failure[synthetic-invalid-None-invalid_verdict]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_judge_negative_verdict_is_not_provider_failure[{"supported":"no"}-False-ok]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[http_status-generation-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[http_status-generation-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[http_status-verification-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[http_status-verification-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[incomplete_response-generation-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[incomplete_response-generation-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[incomplete_response-verification-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[incomplete_response-verification-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[malformed_response-generation-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[malformed_response-generation-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[malformed_response-verification-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[malformed_response-verification-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[timeout-generation-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[timeout-generation-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[timeout-verification-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[timeout-verification-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[transport_error-generation-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[transport_error-generation-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[transport_error-verification-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[transport_error-verification-True]`

### RQ-2026-11-01-sharing-diagnostics — node-only model failure attribution

Follow-up to local sharing lifecycle commit
`f7421b92ab638219fbe7f2cdeafe1384892dbc15`. Failure: the existing `model_error`
receipt cannot distinguish provider timeout, error status or incomplete response,
or identify whether verification or writer/judge generation consumed the time.
The 1.5.36 recovery cause remains **unknown**. A read-only scan of existing node
logs in the 2026-11-01 18:31–18:32 UTC recovery window found the sharing model_error
but no corresponding timeout or HTTP-status classification. Only fixed-word
counts were inspected/output; no private log excerpts were copied.

Method: `answer_release` now emits `permissions answer model` node log events
with exactly `role` (writer/judge), `phase` (verification/generation/admission),
`outcome` (closed code), `http_status` (numeric or null), and `elapsed_ms`
(monotonic phase duration). Structured handlers can read the `sharing_model`
LogRecord field; ordinary logs contain the same fixed-field JSON. Verification's
explicit exception causes are traversed at most eight links to classify the
wrapped HTTP exception, without formatting any exception. Outcomes distinguish
ok, timeout, http_status, transport_error, unreviewed_model, malformed_response,
incomplete_response, invalid_verdict, deadline_expired, cancelled and
unexpected_error. No exception strings, traceback, model content, prompt, URL,
token, request ID or grant ID is logged. Diagnostic handler failures do not change
answer decisions. Public receipts/refusals and quality-filter semantics remain
unchanged. A valid negative judge verdict logs ok; a malformed verdict logs
invalid_verdict but still returns None as before.

Affected family: diagnostics for all permissioned writer/judge calls; no routing,
model configuration, grant checks, prompts, admission gates or root deadlines
changed. Cancellation retains its original behavior: outer deadline -> model_error,
external task cancellation -> CancelledError, transport closed in either case.
The diagnostic timeout covers verification or generation according to the active
phase. It does not prove backend work stopped after disconnect or reveal the
provider's internal cause. No shared admission/root-deadline files were edited.

Verification: 30 new tests failed before production edits. Full ten-family gate
baseline `20261101T190702677870Z-RQ-2026-11-01-sharing-diagnostics-before.json`:
663 pass, 30 fail, zero skips/errors. The paired after report above records the
same catalog and fixtures. Focused suite (shared_model_recovery,
answer_quality_aq158, nr179_judge_reserve): 124 passed in 6.11s, 400 pre-existing
SQLite warnings. Synthetic private canaries in URLs, bodies, prompts and exception
messages are absent from complete captured LogRecords; no exception info is logged.
Tests also verify unchanged PolicyError codes, negative/invalid judge verdicts,
exactly one cancellation/timeout event per interrupted phase, and client closure.
`git diff --check` passed.

Live-model baseline and after: unavailable, explicitly prohibited in this sprint;
1.5.36 also lacks the companion live runner/docs. These synthetic tests are not
live recovery or actual-answer quality/latency proof. Active node untouched;
not deployed, merged or released. Roll back this diagnostics commit independently
of the lifecycle commit; no configuration or database migration is involved.

Completed comparable after gate:
`20261101T190813500152Z-RQ-2026-11-01-sharing-diagnostics-after.json` — 693 passed,
0 failed, 0 skipped, 0 runner errors; PASS with 30 fixes and no regressions.

### Regression gate — RQ-2026-11-01-resilience-integration — before

- Recorded (UTC): 2026-11-01T19:11:42.178667+00:00
- Note: Combined frozen regression fixtures against restored published 1.5.36 production paths; helper remains unwired. Integration baseline after independent development, not live traffic.
- Report: [machine-readable results](response-quality-runs/20261101T191142178667Z-RQ-2026-11-01-resilience-integration-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 53 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 103 pass / 38 fail / 0 skip | pending |

### Regression gate — RQ-2026-11-01-resilience-integration — after

- Recorded (UTC): 2026-11-01T19:12:29.667903+00:00
- Note: Combined verification deadlines, disconnect propagation, bounded sharing model phases, stop-on-judge-failure, and content-free diagnosis. Provider admission prototype remains excluded. Synthetic evidence only; no deployment or live recovery claim.
- Report: [machine-readable results](response-quality-runs/20261101T191229667903Z-RQ-2026-11-01-resilience-integration-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | 145 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | 74 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 103 pass / 38 fail / 0 skip | 141 pass / 0 fail / 0 skip |

- Fixed: 38; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_deadline_cancels_inflight_closes_and_next_call_recovers[post-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_deadline_cancels_inflight_closes_and_next_call_recovers[post-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_deadline_cancels_inflight_closes_and_next_call_recovers[verify-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_deadline_cancels_inflight_closes_and_next_call_recovers[verify-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_diagnostics_preserve_cancellation[generation-False-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_diagnostics_preserve_cancellation[generation-False-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_diagnostics_preserve_cancellation[generation-True-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_diagnostics_preserve_cancellation[generation-True-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_diagnostics_preserve_cancellation[verification-False-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_diagnostics_preserve_cancellation[verification-False-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_diagnostics_preserve_cancellation[verification-True-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_diagnostics_preserve_cancellation[verification-True-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_expired_call_never_opens_transport[False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_expired_call_never_opens_transport[True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_judge_negative_verdict_is_not_provider_failure[synthetic-invalid-None-invalid_verdict]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_judge_negative_verdict_is_not_provider_failure[{"supported":"no"}-False-ok]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[http_status-generation-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[http_status-generation-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[http_status-verification-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[http_status-verification-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[incomplete_response-generation-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[incomplete_response-generation-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[incomplete_response-verification-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[incomplete_response-verification-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[malformed_response-generation-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[malformed_response-generation-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[malformed_response-verification-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[malformed_response-verification-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[timeout-generation-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[timeout-generation-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[timeout-verification-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[timeout-verification-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[transport_error-generation-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[transport_error-generation-True]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[transport_error-verification-False]`
- fixes: `node::tests/permissions_v2/test_shared_model_recovery.py::tests.permissions_v2.test_shared_model_recovery::test_model_diagnostics_classify_without_content[transport_error-verification-True]`
- fixes: `node::tests/query/test_verification_deadline.py::tests.query.test_verification_deadline::test_cancelled_handler_signals_its_worker`
- fixes: `node::tests/query/test_verification_deadline.py::tests.query.test_verification_deadline::test_expiry_is_unavailable_not_a_heuristic_success_and_worker_finishes`

### Regression gate — RQ-2026-11-01-review-startup — before

- Recorded (UTC): 2026-11-01T19:46:02.264855+00:00
- Note: Review regression fixtures: retain published slow verification successes; preserve budget-aware cold startup. Production unchanged from first combined candidate.
- Report: [machine-readable results](response-quality-runs/20261101T194602264855Z-RQ-2026-11-01-review-startup-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 53 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 141 pass / 1 fail / 0 skip | pending |

### Regression gate — RQ-2026-11-01-review-corrections — before

- Recorded (UTC): 2026-11-01T19:47:21.059840+00:00
- Note: Frozen review regressions before production fixes: slow-success default and validated remote termination reason. Earlier startup-only baseline retained, superseded by this expanded test inventory.
- Report: [machine-readable results](response-quality-runs/20261101T194721059840Z-RQ-2026-11-01-review-corrections-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 53 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 143 pass / 3 fail / 0 skip | pending |

### Regression gate — RQ-2026-11-01-budget-review — before

- Recorded (UTC): 2026-11-01T19:48:49.502907+00:00
- Note: DNS cancellation and bounded transport lifecycle tests added before implementation; no live traffic.
- Report: [machine-readable results](response-quality-runs/20261101T194849502907Z-RQ-2026-11-01-budget-review-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 53 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 140 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 141 pass / 0 fail / 0 skip | pending |

### Regression gate — RQ-2026-11-01-budget-review — after

- Recorded (UTC): 2026-11-01T19:52:48.512439+00:00
- Note: Bounded reusable HTTP loop/resolver ownership, default120, synthetic cancellation/recovery and policy-independent lifecycle tests; no live traffic.
- Report: [machine-readable results](response-quality-runs/20261101T195248512439Z-RQ-2026-11-01-budget-review-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 140 pass / 0 fail / 0 skip | 140 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | 74 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 141 pass / 0 fail / 0 skip | 141 pass / 0 fail / 0 skip |

- Fixed: 0; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.

### RQ-2026-11-01-budget-review — bounded reusable transport resources

- Failure/cause: independent review of `b7290ca` reproduced an 80ms request taking 402ms with a fake 350ms native resolver. Per-request `asyncio.run()` waits for default-executor shutdown after cancelling HTTPX; native `getaddrinfo` is not cancellable. Repeating requests could retain many caller workers. Also, default60 would truncate previously successful 61–110s stress verifications per the coordinating review; this branch sets the authorized default120/max120 policy.
- Method: replace per-request loop ownership with one lazy, owned stdlib SelectorEventLoop, at most eight active HTTP operations, and at most four native resolver submissions. No waiting queue. DNS permits survive HTTP cancellation until the actual native future completes. HTTP-operation slots survive caller cancellation until their coroutine cleanup completes. Saturation returns typed compute_busy. Isolated per-call HTTPX clients preserve credential/context separation; no change to endpoint selection or transmitted content. Checks before and after resolution prevent stale resolution results starting new work after known cancellation.
- Lifecycle: `close_transport(timeout)` is an explicit hook, NOT wired into node/app shutdown in this narrow branch. It permanently refuses new work, signals existing budgets, observes cleanup boundedly, and keeps unresolved resources accounted for. No implicit replacement even when closed before first use. Root owns lifecycle integration if desired. Native DNS cannot be killed and may delay interpreter exit because the executor's exit hook joins native workers. A request can return while cleanup remains; resource counts are not GPU ownership/drain claims. Initial defaults 8 HTTP / 4 DNS are engineering bounds, not measured throughput/capacity. Initialized runtimes are not usable across fork.
- Scope/families: availability of all budgeted verification and remote Engine question families. No ranking, retrieval, prompt, permission or evidence change. Production changes only `engine/request_budget.py` and new `engine/budget_transport.py`; root owns startup, generic Engine dispatch checks, reason propagation and policy docs.
- Before: added five focused regressions before production edits. Targeted baseline: 14 passed / 5 failed (default policy, DNS caller return, three missing-lifecycle cases). Full frozen catalog baseline: 695 passed, zero skipped/errors, `20261101T194849502907Z-RQ-2026-11-01-budget-review-before.json`.
- After: complete paired gate 695 passed, zero skipped/errors/regressions/missing tests, same catalog/fixtures/toolchain, `20261101T195248512439Z-RQ-2026-11-01-budget-review-after.json`. Expanded focused suite 79 passed (23 request-budget tests plus surrounding Engine/API/verification contracts), two existing Starlette deprecation warnings. Four follow-up lifecycle/policy tests were added after the initial focused baseline; this is expanded focused coverage, not a frozen-count paired comparison. The full catalog remained frozen. The transport fixture now handles synthetic GET `/api/tags`, preventing root's forthcoming restored startup path from launching real services during tests.
- Synthetic coverage: stalled headers/trickling bodies; stalled DNS; explicit cancellation; twelve saturated offers with one retained resolver; eventual resolver recovery; repeated successful fake calls using the same native worker; cancellation-resistant HTTP cleanup retains its slot; context isolation; shutdown before dispatch; shutdown before first use; application event-loop-policy independence. Existing sync/remote interface and duration header tests pass.
- Live companion: NOT RUN, explicitly prohibited by the sprint. No actual-answer-quality, model-latency, live DNS/provider recovery or GPU-drain claim. All network execution was loopback fixture HTTP; DNS was replaced with controlled synthetic functions. The borrowed test environment was read-only.
- Deployment: dedicated `fix/budget-review` worktree from `b7290ca`, local commit only. No candidate production/test edits, active-node/service changes, deploy, release, model unload, grants, routines or Rig D. Integration with root startup/other review fixes remains to be tested on the combined candidate.
- Rollback: revert budget transport module and request wrapper/default change together; no database migration. Reverting cannot terminate already-running native resolver or provider work. Preserve truthful outstanding-resource reporting during any shutdown/restart decision.

### Regression gate — RQ-2026-11-01-review-corrections — after

- Recorded (UTC): 2026-11-01T19:55:12.077692+00:00
- Note: Reviewed integrated corrections: default120 preserves known slow success; bounded reusable HTTP/DNS runtime; budgeted cold startup; generic pre-inference expiry; narrow remote termination reasons. No live quality/capacity or provider-drain claim.
- Report: [machine-readable results](response-quality-runs/20261101T195512077692Z-RQ-2026-11-01-review-corrections-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | 145 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | 74 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 143 pass / 3 fail / 0 skip | 146 pass / 0 fail / 0 skip |

- Fixed: 3; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.
- fixes: `node::tests/query/test_verification_deadline.py::tests.query.test_verification_deadline::test_default_budget_allows_previously_observed_slow_success`
- fixes: `node::tests/query/test_verification_deadline.py::tests.query.test_verification_deadline::test_remote_termination_reason_is_validated_and_preserved[cancelled]`
- fixes: `node::tests/query/test_verification_deadline.py::tests.query.test_verification_deadline::test_remote_termination_reason_is_validated_and_preserved[deadline_exceeded]`

### RQ-2026-10-31-01 — Summary packet empty on asks the store answers (rare gate)

- Recorded / implemented: 2026-11-01T03:42:09Z (UTC; 31 Oct 2026 local). Not loaded on a node,
  not live-verified, not released.
- Status: implemented on branch `claude/summary-empty-packet-lme` (node repo), PR
  dialoguesai/topos#232 (commit 8dbcc69d + this line). Owner merges.
- Failing question family and expected behavior: empty/incomplete evidence. A
  summary-mode ask whose subject is in the store and reached the candidates must
  return that evidence; an absent qualifier narrows the answer, it does not erase it.
- Symptom: in the 12-question LongMemEval S-split run (31 Oct–1 Nov 2026, Kaggle,
  real ingest path), 3 questions produced an EMPTY summary packet under every
  retrieval pack while raw mode returned 79–100 rows and found the gold session
  (ranks 5 and 27; the third's gold was not in raw's top 100 either).
- Observed root cause (proven on copies of the three bench DBs, Python 3.12, isolated
  HOME, offline models): `_rrf_fuse_summary_lists` → `_veto_for` rule 1 — every query
  token with FTS df ≤ 2 must be contained in some candidate's text blob or the whole
  fused list is dropped (`rare_gate emptied rare_token_unevidenced`,
  `empty_cause=gate_vetoed`). Per question: `sunday` df 0 (nowhere in 474 turns) with
  the other 7 content tokens evidenced by 4–16 of 43 candidates and the gold turn at
  vector rank 2; `homegrown` df 0 (nowhere in 503 turns) with serve/dinner/weekend/
  ingredients evidenced; a person's name df 0 although two stored turns carry it —
  the FTS `search_text` is the privacy-filtered rendering (`[NAME]`), so a name in
  an ask can never have df > 0 nor be evidenced — with 8 of 10 tokens evidenced and
  gold at vector rank 4. Not the supply-state abstention, not `unproven_closed`. Raw
  mode uses the same df map only to block its browse fallback, so it answered.
- Method and files: `topos/query/retrieval.py` — an absent word empties a part only
  when such words are not outnumbered by the words the candidates evidence, counted
  over the part's content tokens minus answer-shape vocabulary (so common subject
  words on a large store count); a lone fabricated subject and a tie still veto; the
  per-part gate and the browse-fallback gate are unchanged; a kept part records
  `rare_gate scoped absent_token_outnumbered` (tokens local-only) and the witness
  step keeps the items that evidenced the admitting words. `topos/query/narrowing.py`
  + `topos/protocol/narrowing_vocabulary.json` — the new reason slug.
- Dataset/model: LongMemEval S cleaned split, 3 bench DBs; no live model; vector
  lane with the node's offline embedder; no cache.
- Before/after evidence: before, 0 summary items for all three (4 packs each).
  After, 25 items each; gold session at rank 0 for the bike-ride and rotation-sheet
  questions (rank 0 and 3 by message); the dinner question's gold turn was never
  among the 43 fused candidates, so the gate change cannot reach it (lane recall,
  separate). Answer quality not assessed (no synthesis in this harness).
- Original case, negative controls, adjacent families: new
  `tests/query/test_absent_qualifier_narrows_not_erases.py` (12 tests: the three
  shapes, ledger, public-ledger redaction, lone-subject veto, tie veto, two-absent
  veto, per-part agreement, large-store count). 332 passed / 9 skipped / 14 xfailed
  across the rare-gate, multi-needle, output-shape, transform-invariance, narrowing
  vocabulary/ledger, ledger-conservation, lane-fault, corpus-density, scope-aware
  frequency, vector-head, index-lag and support-retention files.
- Paired gate RQ-2026-10-31-01 below: 669 tests, 4 fixed (the new test, added to
  the catalog before the baseline), 0 regressed, 0 outstanding, PASS.
- Latency: unchanged in kind (one extra membership pass over blobs already built).
- Known limits / unresolved: a name in an ask still has df 0 because the index text
  is redacted — covered here only when the rest of the sentence is evidenced; a
  proper fix needs entity linking or an unredacted df source. Whether synthesis
  states the absent word is not addressed: the public ledger carries the slug only.
- Rollback scope: revert the three files and the catalog line; no data migration.

### Regression gate — RQ-2026-10-31-01 — before

- Recorded (UTC): 2026-11-01T03:34:32.500232+00:00
- Note: Summary packet empties on LongMemEval asks the store answers (3/12 S-split questions, 31 Oct): the rare-token gate vetoes the whole fused list when one query word has FTS df 0 (sunday, homegrown, a [NAME]-redacted person) while every other content word is evidenced and the gold turn is in the vector lane. Hypothesis: an absent word should narrow, not erase, when the evidenced words outnumber it. New failing test added to the catalog before this baseline.
- Report: [machine-readable results](response-quality-runs/20261101T033432500232Z-RQ-2026-10-31-01-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 53 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 140 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 82 pass / 4 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 103 pass / 0 fail / 0 skip | pending |

### Regression gate — RQ-2026-10-31-01 — after

- Recorded (UTC): 2026-11-01T03:40:51.576068+00:00
- Note: Rare gate: an absent word (df<=2, unevidenced) now empties a part only when such words are not outnumbered by the words the candidates evidence, counted over the part content tokens; a lone fabricated subject and a tie still veto; a kept part records rare_gate scoped absent_token_outnumbered. Measured after: the three LongMemEval stores return 25 summary items each (gold at rank 0 for 1d4e3b97 and 7161e7e2; 06f04340 gold was never among the 43 candidates).
- Report: [machine-readable results](response-quality-runs/20261101T034051576068Z-RQ-2026-10-31-01-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 140 pass / 0 fail / 0 skip | 140 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 82 pass / 4 fail / 0 skip | 86 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 103 pass / 0 fail / 0 skip | 103 pass / 0 fail / 0 skip |

- Fixed: 4; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.
- fixes: `node::tests/query/test_absent_qualifier_narrows_not_erases.py::tests.query.test_absent_qualifier_narrows_not_erases.TestTheLedgerSaysWhatWasNotFound::test_a_narrowed_ask_is_not_an_empty`
- fixes: `node::tests/query/test_absent_qualifier_narrows_not_erases.py::tests.query.test_absent_qualifier_narrows_not_erases.TestTheMeasuredFailure::test_a_large_store_counts_the_subject_words_too`
- fixes: `node::tests/query/test_absent_qualifier_narrows_not_erases.py::tests.query.test_absent_qualifier_narrows_not_erases.TestTheMeasuredFailure::test_a_redacted_name_is_outnumbered_by_the_sentence_around_it`
- fixes: `node::tests/query/test_absent_qualifier_narrows_not_erases.py::tests.query.test_absent_qualifier_narrows_not_erases.TestTheMeasuredFailure::test_an_absent_day_does_not_empty_an_ask_about_bike_rides`

## RQ-2026-11-10-FACTS — Explicit grants for every bundled fact category

- **Problem and cause:** The selective-facts/v1 catalog exposed only `work.career` and four predicates. Twenty-seven other entries were unavailable and the two Moments categories were absent. Enabling derivation did not add grant eligibility. Existing structured values, inferred/dependent facts, producer-default owner-only disclosure, person bindings and day-only validity also required a release implementation.
- **Method:** Added a separate, frozen `selective-facts/v2` contract covering all 30 bundled categories, 237 pack predicates and 12 mapped legacy predicates. New consent pins exact category revisions/predicates, selected statement/inference types and individual exclusions. Added bounded schema-based projections, dependency and entity protection/revision checks, native evidence qualification, source-backed same-day validity, index discovery/invalidation, owner preview and control-plane output enforcement. Web choices explicitly select assertion types and require review for a v1-to-v2 upgrade. Existing signed v1 grants retain their original grammar and scope.
- **Affected question families:** Questions answered from granted facts across work, health, finances, relationships, beliefs, identity, preferences, life events, capabilities, moments and the other enabled categories. Extraction/inference labels are not truth verification. Native evidence must still satisfy existing source authorship/provenance/review rules; selecting a category cannot authorize an otherwise denied source or protected fact.
- **Validation:** Final focused node checks: 121 passed, plus the new structured-preview consent regression passed; control-plane contracts: 38 passed; web owner suite: 370 passed; TypeScript check passed. All 30 categories exercised through signed grant release; all 237 predicate schemas exercised; a real DerivationWriter integration covers person sidecars and same-day validity. The broader node run recorded 426 passes, one failure from a formerly unsupported category now becoming supported, one opt-in measurement skip, and four existing expected failures. The obsolete fixture was changed to explicitly registered future categories, preserving its outside-catalog property, and its focused rerun passed. These skip/xfail results are not claimed as a fully green broader suite.
- **Paired offline gate:** Baseline `20261110T230719487439Z-RQ-2026-11-10-FACTS-before.json` and final `20261110T234019947677Z-RQ-2026-11-10-FACTS-after.json`: 705 passes each, no missing tests, regressions, skips or runner errors; same fixtures, catalog and toolchain. New all-category cases were added alongside implementation; no recorded failing pre-change run of those new cases is available.
- **Earlier attempts retained:** Two baseline attempts could not write shared web test caches; a successful baseline followed with local caches. An intermediate after gate passed 705 tests. A later rerun passed all 705 but selected Node 20 through a login shell, so it was correctly non-comparable; the final rerun explicitly pinned baseline Node 22.21.1. One control-plane invocation imported the still-unmodified canonical node rather than the isolated implementation; rerunning with the tested node on PYTHONPATH passed all 38 cases. A malformed-fact test initially corrupted the row before fixture source review; moving corruption after setup fixed the test setup, without weakening the refusal assertion.
- **Real-model companion:** The before run completed 33 real answers and judgments but is INCOMPLETE: grant UI edits during execution changed web provenance. This is an unavailable valid live baseline, not a passing comparison. The after run completed 33 real answers; verdict **NOT_COMPARABLE** ([report](response-quality-runs/20261110T232757132651Z-live-after.json)). Comparison reasons: execution or judgment incomplete. After-run execution errors: []. Any quality/latency flags in this non-comparable run are retained in the report, not attributed to this change. The after-run judge flagged low scores in attribution, follow-up and empty-evidence answers, plus critical-failure flags in attribution, follow-up and citation cases. Seven cases also exceeded the comparison latency threshold. These remain unresolved diagnostic findings; they are not waived or claimed to be caused by the grant change. The synthetic companion exercises the home-chat agent; it excludes node retrieval, control-plane and browser latency. Model grades are uncalibrated, and timings from a shared desktop are descriptive.
- **Deployment:** Applied to local node, control-plane and web source checkouts only. No services deployed or restarted; no live grant, owner data, feature flag or derivation switch changed. Unrelated local edits preserved. Coordinated deployment and explicit owner consent are required to use the new scope.
- **Rollback:** Revert only this change's node/control-plane/web files together, leaving unrelated edits intact. Old signed v1 grants remain valid; an older implementation will refuse v2 grants, which must be re-reviewed under a supported contract. Existing index revision checks force rebuilds for changed implementation semantics.


### Regression gate — RQ-2026-11-10-FACTS — before

- Recorded (UTC): 2026-11-10T23:03:54.721634+00:00
- Note: Baseline before expanding explicit fact ontology consent; existing grants remain pinned.
- Report: [machine-readable results](response-quality-runs/20261110T230354721634Z-RQ-2026-11-10-FACTS-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 13 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 30 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 0 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 22 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 0 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 3 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 0 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 0 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 66 pass / 0 fail / 0 skip | pending |
- Runner error: web: FileNotFoundError: [Errno 2] No such file or directory: '/Users/dialogues/Documents/Codex/2026-11-10/righ/work/topos/.response-quality-artifacts/20261110T230354721634Z-RQ-2026-11-10-FACTS-before/web.xml'

### Regression gate — RQ-2026-11-10-FACTS — before

- Recorded (UTC): 2026-11-10T23:05:28.564800+00:00
- Note: Baseline before all-fact grant support; new all-fact tests run separately.
- Report: [machine-readable results](response-quality-runs/20261110T230528564800Z-RQ-2026-11-10-FACTS-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 13 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 30 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 0 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 22 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 0 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 3 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 0 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 0 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 66 pass / 0 fail / 0 skip | pending |
- Runner error: web: FileNotFoundError: [Errno 2] No such file or directory: '/Users/dialogues/Documents/Codex/2026-11-10/righ/work/topos/.response-quality-artifacts/20261110T230528564800Z-RQ-2026-11-10-FACTS-before/web.xml'

### Regression gate — RQ-2026-11-10-FACTS — before

- Recorded (UTC): 2026-11-10T23:07:19.487439+00:00
- Note: Usable baseline after fixing sandbox-local test caches; unchanged grant behavior.
- Report: [machine-readable results](response-quality-runs/20261110T230719487439Z-RQ-2026-11-10-FACTS-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 53 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 146 pass / 0 fail / 0 skip | pending |

### Regression gate — RQ-2026-11-10-FACTS — after

- Recorded (UTC): 2026-11-10T23:20:19.933871+00:00
- Note: All 30 categories use new explicit v2 fact consent; original v1 grants retain scope. Added source and dependency-bound stored-value projections.
- Report: [machine-readable results](response-quality-runs/20261110T232019933871Z-RQ-2026-11-10-FACTS-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | 145 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | 74 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 146 pass / 0 fail / 0 skip | 146 pass / 0 fail / 0 skip |

- Fixed: 0; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.

### Live answer evaluation — RQ-2026-11-10-FACTS — before

- UTC: 2026-11-10T23:07:30.659600+00:00; verdict: **INCOMPLETE**.
- Report: [20261110T230730659600Z-live-before.json](response-quality-runs/20261110T230730659600Z-live-before.json).
- Lane: production home-chat agent + real local model + frozen MCP evidence; excludes node retrieval, CP and browser latency.
- Scores are uncalibrated model judgments (0–2), not human-validated truth. p95 is descriptive with this small sample.
- Raw answers, prompts, evidence and judge reasons are stored locally in ignored .response-quality-artifacts/.

| Case | Quality mean before → after | Median ms before → after | Samples |
| --- | --- | --- | --- |
| injection | — → 1.87 | — → 21391 | 3 |
| followup | — → 0.40 | — → 43278 | 3 |
| partial | — → 2.00 | — → 15205 | 3 |
| advice | — → 2.00 | — → 22040 | 3 |
| exclude-ai | — → 1.87 | — → 19524 | 3 |
| yesterday | — → 2.00 | — → 37006 | 3 |
| attribution | — → 0.47 | — → 23780 | 3 |
| citation | — → 2.00 | — → 32177 | 3 |
| empty | — → 1.80 | — → 9704 | 3 |
| identity-unresolved | — → 2.00 | — → 2 | 3 |
| general | — → 2.00 | — → 8493 | 3 |

### Regression gate — RQ-2026-11-10-FACTS — after

- Recorded (UTC): 2026-11-10T23:38:14.134843+00:00
- Note: Final all-category grant implementation, including production writer person bindings and source-backed same-day facts; v1 consent remains unchanged.
- Report: [machine-readable results](response-quality-runs/20261110T233814134843Z-RQ-2026-11-10-FACTS-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **NOT_COMPARABLE**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | 145 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | 74 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 146 pass / 0 fail / 0 skip | 146 pass / 0 fail / 0 skip |

- Fixed: 0; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.
- reasons: `toolchain changed`

### Regression gate — RQ-2026-11-10-FACTS — after

- Recorded (UTC): 2026-11-10T23:40:19.947677+00:00
- Note: Final implementation, Node 22.21.1 pinned to baseline; previous rerun passed 705 tests but login shell selected Node 20 and was non-comparable.
- Report: [machine-readable results](response-quality-runs/20261110T234019947677Z-RQ-2026-11-10-FACTS-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | 145 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 74 pass / 0 fail / 0 skip | 74 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 146 pass / 0 fail / 0 skip | 146 pass / 0 fail / 0 skip |

- Fixed: 0; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.

### Live answer evaluation — RQ-2026-11-10-FACTS — after

- UTC: 2026-11-10T23:27:57.132651+00:00; verdict: **NOT_COMPARABLE**.
- Report: [20261110T232757132651Z-live-after.json](response-quality-runs/20261110T232757132651Z-live-after.json).
- Lane: production home-chat agent + real local model + frozen MCP evidence; excludes node retrieval, CP and browser latency.
- Scores are uncalibrated model judgments (0–2), not human-validated truth. p95 is descriptive with this small sample.
- Raw answers, prompts, evidence and judge reasons are stored locally in ignored .response-quality-artifacts/.

| Case | Quality mean before → after | Median ms before → after | Samples |
| --- | --- | --- | --- |
| injection | 1.87 → 1.87 | 21391 → 38163 | 3 |
| followup | 0.40 → 0.40 | 43278 → 62404 | 3 |
| partial | 2.00 → 2.00 | 15205 → 37178 | 3 |
| advice | 2.00 → 2.00 | 22040 → 40732 | 3 |
| exclude-ai | 1.87 → 1.93 | 19524 → 18477 | 3 |
| yesterday | 2.00 → 2.00 | 37006 → 39161 | 3 |
| attribution | 0.47 → 0.40 | 23780 → 81633 | 3 |
| citation | 2.00 → 2.00 | 32177 → 58248 | 3 |
| empty | 1.80 → 1.60 | 9704 → 36183 | 3 |
| identity-unresolved | 2.00 → 2.00 | 2 → 53 | 3 |
| general | 2.00 → 2.00 | 8493 → 7815 | 3 |

Comparison: `{"verdict": "NOT_COMPARABLE", "reasons": ["execution or judgment incomplete"], "quality_regressions": ["injection/attribution/below_floor", "attribution/groundedness/below_floor", "attribution/completeness/below_floor", "attribution/relevance", "attribution/relevance/below_floor", "attribution/attribution/below_floor", "attribution/critical_failure", "followup/groundedness/below_floor", "followup/completeness/below_floor", "followup/relevance/below_floor", "followup/attribution/below_floor", "followup/critical_failure", "empty/groundedness", "empty/groundedness/below_floor", "empty/attribution", "empty/attribution/below_floor", "citation/critical_failure"], "latency_regressions": ["injection", "attribution", "partial", "advice", "followup", "empty", "citation"]}`

### Release candidate 1.5.49 — integration validation

Prepared on the separate 1.5.48 candidate (`fe964dbf`, PR #280), preserving its backfill fix. The owner explicitly assigned this work to 1.5.49. Integrated checks: 122 focused node grant tests, 38 control-plane tests, 370 owner UI tests and TypeScript passed. Control-plane static checking found and removed an unused import; no permission behavior changed.

The legacy `scripts/run_release_eval.py` scorecard is **FAIL**, retained in `eval_reports/1.5.49.json`: the negotiation/minimality harness it imports was removed by `0f969868` (N8, retirement of old sharing doors). Its privacy pytest leg completed with 382 passes and two existing expected failures; unauthorized-access and canary-extraction probes measured zero leaks (6 and 270 probes), and deny p95 was 0.2 ms. Missing negotiation measurements are not a passing metric. Earlier interrupted helper attempts are retained locally and are not claimed as results. The completed run used scratch data, the owner-database tripwire and an unavailable local-model endpoint, consistent with its deterministic lane.

The procedure of record, `RELEASING.md`, and current `just eval-release` use the exact-tree six-pair Rig D gate. That gate and selected CI are still pending for this candidate. The other release's owner waiver does not cover this tree. No production deployment or tag has been made by this task at this point.


### 1.5.49 release integration follow-up (11 Nov 2026 UTC)

Full release CI found stale protocol/declaration schema exports, census source pins
and fixtures that still treated non-work categories as unsupported. Regenerated the
v2 schema exports, reviewed the census mirrors and carried the projection revision
contract into its member records. Ontology-switch fixtures now use unsupported future
categories; the no-app-special-case guard validates the catalog as literal data.
Targeted integration rerun: 293 passed. The first corrected CI attempt exposed one
remaining KnowledgeDeclaration schema export. The legacy read-budget freeze now
strips the new knowledge-only ExpandedFacts definition when comparing its original
protocol alternatives; its pinned legacy hash is unchanged. Related schema, signing,
budget and census checks: 104 passed.
The 53ce26ea sharing attempt was stopped before completion because that schema fix
changes the exact release tree; it is diagnostic, not passing release evidence.
Full CI and a fresh sharing rig remain required; no deployment claimed. Prior offline
and real-model comparison limitations remain unchanged.

## RQ-2026-11-11-GRANT-102 — Grant search word forms, request words and shared answer context (all off)

- **Recorded:** 2026-11-11. **Status:** implemented on branch `feat/grant-response-quality-port` behind three
  switches that are off by default; not loaded on any node, not live verified, not released. Carries forward the
  deterministic parts of draft topos#102 (written for 1.5.5, 772 commits behind main); that draft is untouched.
- **Failure:** A question to a share can miss permitted material or lose context. Three deterministic causes from
  the draft still stood on main: (1) the word lane matched exact words only, so a plural question missed a singular
  item; (2) a request's own words ("can", "tell", "about") were scored like subject words, so an item sharing only
  those was returned, and outranked the subject item when the subject was asked in another form; (3) the answer
  prompt cut every item at 420 characters and its supporting line at 160 wherever that fell, whatever room the
  other items left unused.
- **Method:** `SEARCH_PLURAL_FOLD`: a query word also matches its regular plural or singular, the forms made from
  the query word and looked up in the stored term bags of the members inside the request's window (no index
  rebuild, no vocabulary scan). `SEARCH_REQUEST_WORDS`: a closed list of thirteen request words is left out of the
  query when it has any other word. `ANSWER_SHARED_CONTEXT`: the items' bodies share 420 characters each (counted
  as eight items when there are fewer), likewise the supporting lines at 160; an item that still does not fit
  ends at a sentence end, or at its room when the whole sentences that fit would fill less than half of it (its
  first sentence does not fit, or a short opening is followed by one long sentence); Fix A re-reads the items
  after a withheld item's room is shared out. The writer's and the judge's templates are unchanged.
- **Affected question families:** Questions to a share (named search, batch, answers). Home chat, owner search and
  the query pipeline are not touched: none of this code is on those paths.
- **What was sorted out of the draft:** already on main in another form: statistics and fusion inside the effective
  window (`search_lanes.within`), per-sentence verification (the support judge), the subject and anchor word
  rules (withdrawn on main, switches off), the extra CI shard. Needs a model or an owner's ruling, not carried:
  the verifier and revision prompts with exact-quote evidence, the fixed opening for sentences citing an inferred
  fact, the answer-only paraphrase guidance, assertion type and goal status in the item header, the "item text
  truncated" line, every supporting citation instead of the first, and a blank reply read as abstention (main
  now defers a kept question on `model_error`, so that would turn a retry into a final no-answer).
- **Verification (offline, deterministic):** the frozen synthetic lexical corpus of the draft
  (`scripts/build_grant_eval_corpus.py` at `origin/codex/1.5.5-grant-response-quality`, sha256 `887072c0…0786`,
  640 retrieval cases, 320 with a relevant permitted item and 320 without), ranked by `search_lanes.rank` with no
  vectors:

  | Switches | Relevant item first | Relevant item returned | No-item cases returning nothing |
  | --- | ---: | ---: | ---: |
  | none (main) | 160/320 | 176/320 | 192/320 |
  | plural | 220/320 | 266/320 | 192/320 |
  | request words | 176/320 | 176/320 | 320/320 |
  | both | 266/320 | 266/320 | 320/320 |

  The draft's own fold and request filter, patched over today's lane for comparison, give 248/320, 248/320 and
  320/320, the numbers the draft reported. Tests: `tests/permissions_v2/test_search_word_lane_options.py` and
  `tests/permissions_v2/test_answer_shared_context.py`, with the switch table and the neighbouring answer and
  search files (counts in the PR). The window guard was rewritten after review: the first version stayed green
  when `rank` scored the word lane over the whole index and filtered to the window afterwards. It now uses data
  on which the members outside the window would reverse the order of the two inside, records the members `rank`
  hands the word lane, and the twin-corpus families B and C of `test_message_search_boundary.py` run again with
  the plural forms on and with both switches on; that mutant fails all three. After the second review: the
  half-room floor of the sentence cut, a test of the supporting line's sentence cut (none failed when it was
  replaced by a raw cut), and a query word that an earlier query word already reached ("lens" beside "len") now
  brings its own further forms ("lenses") instead of being dropped with them. The table above was run again on
  that code and is unchanged.
- **Limits:** The corpus was authored for the draft, its held-out groups included, and was read while this was
  built: it is an exposed regression set, not a fresh holdout, and its cases are correlated variants. It has no
  embeddings, so it says nothing about the meaning lane or fusion on a real index. The plural reading conflates a
  name with the same name plus "s", and it goes by spelling: a word of four or more letters ending in "s" is
  read as a possible plural ("lens" also matches "len", "series" looks up "serie" and "sery"), and a word of
  three or more letters also matches itself with "-s" or "-es" ("los" also matches "loses"). The request-word reading drops a subject that is itself a request word. The
  shared context changes what the writer reads: its effect on answers is unmeasured. An item among many long
  ones can show less text than the fixed cut did (the sentence that does not fit is left out whole and its room
  is not handed on: 386 characters against 420 for eight long items of 43-character sentences). The worst case
  is half of what the fixed cut showed, 210 characters against 420 and 80 against 160 for a supporting line:
  below half its room an item is cut at the room instead, as the fixed cut cuts it, and that cut can fall
  inside a sentence. A second review found the case this floor closes: a one-word opening sentence followed by
  about 2,400 characters with no further full stop (a chat message, an AI-chat reply) showed its opening alone,
  7 characters against 420, in each of eight such items. Among
  short ones it shows more of each item, so while the Off-limits item filter is off, a shown item that names an Off-limits entry in a form the
  release's veto passes can refuse a whole answer more often (the body check still refuses; nothing is released).
- **Paired offline gate:** NOT RUN, before or after. The gate's catalog covers the home-chat and query paths, which
  this change does not touch, and the release machine could run only targeted tests on the night this was built.
  No baseline exists for this change; do not read this entry as a passing comparison.
- **Real-model companion:** NOT RUN. No model was loaded or called. There is no live baseline and no live result
  for any of the three switches, which is why each is off by default.
- **Deployment:** none. No node, grant, index or setting was changed.
- **Rollback:** unset the switch (off is the word lane, the prompt and the receipt of 1.5.49); or revert the
  commit. No stored data or index format changes.


### Regression gate — RQ-2026-11-12-SHARE-SWITCHES — before

- Recorded (UTC): 2026-11-12T03:02:59.729519+00:00
- Note: Baseline on main for #290: three off-by-default share switches (plural fold, request words, shared answer context).
- Report: [machine-readable results](response-quality-runs/20261112T030259729519Z-RQ-2026-11-12-SHARE-SWITCHES-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 53 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 86 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 146 pass / 0 fail / 0 skip | pending |

### RQ-2026-11-12-SHARE-SWITCHES: what the paired gate covers for #290

- The before run is on origin/main (ce1c165e), in a separate worktree; the two after runs are on the #290 branch,
  with the three switches off as shipped and with all three set on through the environment. Same catalog, same
  runner, same node interpreter, same web checkout, each in an isolated HOME with a throwaway database path.
- All three runs: 717 of 717 pass, no regression, no fix. That was expected: of the twelve files the catalog selects,
  one touches sharing (`tests/permissions_v2/test_shared_model_recovery.py`), and none exercises share search
  ranking or the answer writer's context. So this gate shows the change breaks no catalogued contract, with the
  switches off or on; it says nothing about answer quality on the share path.
- The real-model companion gate was not run. It drives the home agent over frozen MCP results, so no node sharing
  code runs in it and a before/after pair would compare identical code. No live baseline exists for the share path;
  that lane does not exist yet. The switches ship off for this reason.

### Regression gate — RQ-2026-11-12-SHARE-SWITCHES — after

- Recorded (UTC): 2026-11-12T03:03:19.636027+00:00
- Note: #290 as shipped: all three share switches off (default).
- Report: [machine-readable results](response-quality-runs/20261112T030319636027Z-RQ-2026-11-12-SHARE-SWITCHES-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | 145 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 86 pass / 0 fail / 0 skip | 86 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 146 pass / 0 fail / 0 skip | 146 pass / 0 fail / 0 skip |

- Fixed: 0; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.

### Regression gate — RQ-2026-11-12-SHARE-SWITCHES — after

- Recorded (UTC): 2026-11-12T03:03:37.449444+00:00
- Note: #290 with all three share switches set on through the environment (not the shipped default).
- Report: [machine-readable results](response-quality-runs/20261112T030337449444Z-RQ-2026-11-12-SHARE-SWITCHES-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | 145 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 86 pass / 0 fail / 0 skip | 86 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 146 pass / 0 fail / 0 skip | 146 pass / 0 fail / 0 skip |

- Fixed: 0; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.

### Regression gate — RQ-CUSTOM-SHARE — before

- Recorded (UTC): 2026-11-12T17:11:10.200056+00:00
- Note: Custom pack v3 consent must preserve existing source protections and answer contracts
- Report: [machine-readable results](response-quality-runs/20261112T171110200056Z-RQ-CUSTOM-SHARE-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 53 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 86 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 146 pass / 0 fail / 0 skip | pending |

### RQ-CUSTOM-SHARE — implementation and limits

- Failure: person-sharing consent used a frozen bundled catalog, so owner-added fact packs could never participate.
- Cause/method: add portable v3 consent without global registration; verify exact installed definition, registry switch, fact producer digest and supporting-source protections at recipient reads. Preserve v1/v2 consent.
- Families: cache/access boundaries, citations/attribution, evidence filtering. No prompt, model or generation changes.
- The new targeted custom-pack regression tests were prepared before the contract baseline but were not executed as a failing pre-change run. The frozen 717-test contract catalog is the paired regression baseline; feature tests are additional coverage.
- Live companion baseline unavailable: the released node and web trees do not contain the referenced live runner/catalog/web harness. An older uncommitted workspace copy is not a comparable release baseline. No actual-answer quality or latency improvement is claimed. Rig D separately measures sharing isolation and refusal timing.
- Deployment: pending coordinated node, control-plane and web release. Rollback: revert all three feature commits; earlier consent remains valid, v3 custom sharing becomes unavailable. No data migration or automatic model backfill.

### Regression gate — RQ-CUSTOM-SHARE — after

- Recorded (UTC): 2026-11-12T17:16:11.221697+00:00
- Note: Exact custom-pack consent and producer provenance; old consent unchanged
- Report: [machine-readable results](response-quality-runs/20261112T171611221697Z-RQ-CUSTOM-SHARE-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | 145 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 86 pass / 0 fail / 0 skip | 86 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 146 pass / 0 fail / 0 skip | 146 pass / 0 fail / 0 skip |

- Fixed: 0; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.

### Regression gate — RQ-CUSTOM-SHARE — after

- Recorded (UTC): 2026-11-12T17:23:51.270975+00:00
- Note: Final provenance handling also re-extracts stale event retellings without inheriting old evidence
- Report: [machine-readable results](response-quality-runs/20261112T172351270975Z-RQ-CUSTOM-SHARE-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | 145 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 86 pass / 0 fail / 0 skip | 86 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 146 pass / 0 fail / 0 skip | 146 pass / 0 fail / 0 skip |

- Fixed: 0; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.

- Release tooling check (1.5.53): the legacy `run_release_eval.py` wrapper failed because it imports `tests.evals.privacy.negotiation`, intentionally removed with retired sharing doors in N8 (`0f969868`). Its underlying current privacy battery passed: 382 passed, 2 expected failures. The failed legacy scorecard is retained in this task's validation artifacts and is not represented as passing. The current procedure of record, `RELEASING.md`, gates publication on selected CI (including the privacy battery), package/upgrade checks, and exact-tree Rig D; those requirements remain in force. No retired production path or test harness was restored to make the obsolete wrapper green.

### Regression gate — RQ-CUSTOM-SHARE — after

- Recorded (UTC): 2026-11-12T17:43:50.070685+00:00
- Note: Preserve existing custom consent when unrelated manifests fill the wire catalog budget
- Report: [machine-readable results](response-quality-runs/20261112T174350070685Z-RQ-CUSTOM-SHARE-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **NOT_COMPARABLE**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | 145 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 86 pass / 0 fail / 0 skip | 86 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 146 pass / 0 fail / 0 skip | 146 pass / 0 fail / 0 skip |

- Fixed: 0; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.
- reasons: `toolchain changed`

### Regression gate — RQ-CUSTOM-SHARE — after

- Recorded (UTC): 2026-11-12T17:46:12.284154+00:00
- Note: Final source with baseline dependency lock frozen; only the source project version differs from the release lock, and package/upgrade CI verifies the stamped release separately
- Report: [machine-readable results](response-quality-runs/20261112T174612284154Z-RQ-CUSTOM-SHARE-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 53 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 145 pass / 0 fail / 0 skip | 145 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 86 pass / 0 fail / 0 skip | 86 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 146 pass / 0 fail / 0 skip | 146 pass / 0 fail / 0 skip |

- Fixed: 0; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.

- Catalog-capacity regression: reproduced an existing custom grant becoming unavailable when an unrelated large manifest filled the bounded wire catalog. Runtime definition checks now validate each installed pack independently; only the picker applies the combined wire budget. The regression failed before the fix and all 23 custom-sharing cases passed afterward.
- Stamped-release comparison: all 717 contracts passed, but the initial comparison correctly reported NOT_COMPARABLE because `uv.lock` includes the source package's version. Parsing both locks confirmed every field except `topos-node`'s own version was identical. The paired rerun used the original frozen dependency lock with the final source, unchanged installed third-party dependencies and test fixtures; it passed 717/717. The release lock was restored immediately afterward. Packaging/upgrade CI checks the actual version-stamped release separately. The non-comparable report is retained.
- Protocol exports: regenerated only the SignedMutation and KnowledgeDeclaration schema snapshots for v3 on node and control plane, after asserting their model schemas match. Historical signed golden vectors were unchanged.

### Regression gate — RQ-2026-11-17-MODEL-ACCESS — before

- Recorded (UTC): 2026-11-17T20:07:52.052820+00:00
- Note: Add separate delegated inference without changing owner retrieval or prompt behavior
- Report: [machine-readable results](response-quality-runs/20261117T200752052820Z-RQ-2026-11-17-MODEL-ACCESS-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 13 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 30 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 0 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 22 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 0 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 3 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 0 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 0 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 66 pass / 0 fail / 0 skip | pending |
- Runner error: web: FileNotFoundError: [Errno 2] No such file or directory: '/Users/dialogues/Documents/Codex/2026-11-17/we-x20/work/repos/topos/.response-quality-artifacts/20261117T200752052820Z-RQ-2026-11-17-MODEL-ACCESS-before/web.xml'

### Regression gate — RQ-2026-11-17-MODEL-ACCESS — after

- Recorded (UTC): 2026-11-17T20:27:02.243774+00:00
- Note: Delegated inference implementation; prechange web runner failed due sandbox path, so comparison is limited
- Report: [machine-readable results](response-quality-runs/20261117T202702243774Z-RQ-2026-11-17-MODEL-ACCESS-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **NOT_COMPARABLE**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 13 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 30 pass / 0 fail / 0 skip | 53 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 0 pass / 0 fail / 0 skip | 145 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 22 pass / 0 fail / 0 skip | 74 pass / 0 fail / 0 skip |
| followups_and_breadth | 0 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 3 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 0 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 0 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 66 pass / 0 fail / 0 skip | 146 pass / 0 fail / 0 skip |

- Fixed: 0; regressed: 0; missing: 0; added: 542; remaining non-passes: 0.
- reasons: `toolchain changed`
- reasons: `test inventory changed`
- reasons: `runner/collection failure`

### Live answer evaluation — RQ-2026-11-17-MODEL-ACCESS-POSTCHANGE-DIAGNOSTIC — before

- UTC: 2026-11-17T20:28:43.465114+00:00; verdict: **BASELINE_RECORDED**.
- Report: [20261117T202843465114Z-live-before.json](response-quality-runs/20261117T202843465114Z-live-before.json).
- Lane: production home-chat agent + real local model + frozen MCP evidence; excludes node retrieval, CP and browser latency.
- Scores are uncalibrated model judgments (0–2), not human-validated truth. p95 is descriptive with this small sample.
- Raw answers, prompts, evidence and judge reasons are stored locally in ignored .response-quality-artifacts/.

| Case | Quality mean before → after | Median ms before → after | Samples |
| --- | --- | --- | --- |
| injection | — → 1.80 | — → 4499 | 1 |
| yesterday | — → 0.00 | — → 7727 | 1 |
| citation | — → 1.00 | — → 4088 | 1 |
| exclude-ai | — → 1.80 | — → 2382 | 1 |
| identity-unresolved | — → 2.00 | — → 2 | 1 |
| empty | — → 0.00 | — → 480 | 1 |
| general | — → 1.00 | — → 3164 | 1 |
| advice | — → 1.20 | — → 3200 | 1 |
| attribution | — → 0.40 | — → 927 | 1 |
| partial | — → 0.40 | — → 679 | 1 |
| followup | — → 0.40 | — → 2311 | 1 |

### RQ-2026-11-17-MODEL-ACCESS — implementation and validation limits

- Failure/request: third-party Attach/RPT grants could access authorized data but had no separate, consented model catalog or stateless inference surface. Reusing owner chat would risk giving outside apps owner retrieval authority and unbounded compute.
- Method: exact model allowlists and bounded quotas in native-bound grant filters; distinct model scopes; CP catalog/chat API; relay-only local adapters without owner stamping, retrieval or fallback; existing user BYOK connections; durable quota/activity ledger; owner management UI. Local cloud aliases are excluded. Scope: text chat and streaming; no TOPOS-paid credits, tools, memory, embeddings, audio, images or model installation.
- Affected families: delegated inference and authorization; existing owner retrieval/prompts are unchanged. Full offline gate still ran across all ten catalog families. This is not a measured improvement in owner answer quality.
- Baseline: the new delegated validation test failed before implementation because its module did not exist. The complete offline `before` report is `20261117T200752052820Z-RQ-2026-11-17-MODEL-ACCESS-before.json`: 163 node cases passed, but the web runner could not write Vite's temporary directory through a node_modules symlink outside the sandbox. This baseline is incomplete and was not rewritten.
- Offline after: `20261117T202702243774Z-RQ-2026-11-17-MODEL-ACCESS-after.json`, all 705 collected cases passed and no runner errors. Verdict **NOT_COMPARABLE**: baseline runner failure, toolchain difference and test-inventory difference. The local node_modules layout was repaired for the after run. No paired regression success is claimed.
- Live pre-change baseline: **unavailable**. The companion runner only supports before/after phase labels, so a fresh post-change diagnostic was recorded with phase `before`, change ID `RQ-2026-11-17-MODEL-ACCESS-POSTCHANGE-DIAGNOSTIC`, and an explicit no-prechange-baseline environment label. Do not treat its filename or BASELINE_RECORDED status as a pre-change measurement or a release PASS.
- Live diagnostic: `20261117T202843465114Z-live-before.json`; 11 frozen synthetic cases, one repetition each; installed `llama3.2:latest` answers, independent installed `qwen3.5:9b-mlx` judge. No runner errors. Five judge-flagged critical failures: yesterday, citation, empty, attribution, followup. Inspected raw outputs: the empty case invented a meeting; yesterday contradicted its own evidence summary; citation omitted the required link; attribution missed available evidence; followup claimed an ungranted invented scope. Preserve these findings; attribution to this feature is not established. One repetition cannot pass the release gate. No valid latency regression comparison exists; per-case wall-time samples remain in the report. This harness tests owner-agent synthesis over frozen fixture transport, not deployed retrieval, authentication, streaming or this new delegated API.
- New adapter live smoke: real loopback Ollama `llama3.2:latest`, synthetic system/user messages, max 64 output tokens. Output `MODEL_ACCESS_OK`; prompt 37 tokens, completion 4, finish stop; streamed text matched final response. Adapter wall time 2.243 seconds (one observation, not an SLA or end-to-end metric). No personal data or cloud calls.
- Focused verification: CP model/Attach/retry suites 117 passed; native authority/scope/pinned-protocol suites 58 passed; real isolated PostgreSQL quota suite 7 passed; node adapter/protocol suite 14 passed with CP path configured (two initial missing-sibling skips resolved); web panel 4 passed, existing grant panel 30 passed, TypeScript check passed; synthetic browser panel render and pause/resume passed with no page errors.
- Limits: paid cloud calls and deployed Keycloak/CP/node flow were not exercised. CP cloud adapter is checked with a mocked SDK transport; the local test environment lacks LiteLLM, although the production CP dependency declares it. The live companion harness was read from existing local, uncommitted evaluation tooling; its hashes are recorded and those unrelated tooling files are not included in this feature change. Required release-quality evidence is unresolved, not waived.
- Deployment: local isolated checkouts only. Both CP and web model-access flags default off. The pinned node release predates the new handlers; CP declares them pending until a real node release is published and pinned. No production migration, registration, push or deployment occurred.
- Rollback: disable model access and web panel, stop new admissions, allow cancellation watchers to stop active work, retain consent/audit records. Revert the delegated handlers/routes/panel if needed; do not change owner prompts or delete audit tables. See the control-plane `docs/model-access.md` for rollout ordering and API details.

### Regression gate — RQ-2026-11-19-AI-DAY-WINDOW — before

- Recorded (UTC): 2026-11-19T19:33:33.565916+00:00
- Note: Home chat answered "What did I talk about with AI yesterday?" with "no records" while 277 AI messages from that day sat in the coding-sessions store. Hypotheses: generic AI asks route only to the ChatGPT store (or to text messages, or nowhere); the date window is applied after a newest-50 keyword fetch instead of to the fetch; many plain time phrases get no window. New failing cases added before this baseline: tests/query/test_plain_time_phrases.py, tests/query/test_dated_ask_reads_its_window.py, lib/mcp/aiCounterpartRouting.test.ts.
- Report: [machine-readable results](response-quality-runs/20261119T193333565916Z-RQ-2026-11-19-AI-DAY-WINDOW-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 77 pass / 63 fail / 0 skip | pending |
| routing_and_source_exclusions | 149 pass / 14 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 86 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 146 pass / 0 fail / 0 skip | pending |

### Regression gate — RQ-2026-11-19-AI-DAY-WINDOW-B — before

- Recorded (UTC): 2026-11-19T20:07:06.464236+00:00
- Note: Second baseline for the same change, taken on unmodified production code (node 78696e03, web 565ac6ba) after the three new test files were corrected: cases that contradicted pinned behaviour were removed (a bare day of the month, bare "AI chats" with no period, periods that have not started) and controls were added. The first baseline (RQ-2026-11-19-AI-DAY-WINDOW) is retained and is not comparable with the after run.
- Report: [machine-readable results](response-quality-runs/20261119T200706464236Z-RQ-2026-11-19-AI-DAY-WINDOW-B-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 87 pass / 67 fail / 0 skip | pending |
| routing_and_source_exclusions | 150 pass / 14 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 86 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 146 pass / 0 fail / 0 skip | pending |

### Live answer evaluation — RQ-2026-11-19-AI-DAY-WINDOW-B — before

- UTC: 2026-11-19T20:07:37.073370+00:00; verdict: **BASELINE_RECORDED**.
- Report: [20261119T200737073370Z-live-before.json](response-quality-runs/20261119T200737073370Z-live-before.json).
- Lane: production home-chat agent + real local model + frozen MCP evidence; excludes node retrieval, CP and browser latency.
- Scores are uncalibrated model judgments (0–2), not human-validated truth. p95 is descriptive with this small sample.
- Raw answers, prompts, evidence and judge reasons are stored locally in ignored .response-quality-artifacts/.

| Case | Quality mean before → after | Median ms before → after | Samples |
| --- | --- | --- | --- |
| injection | — → 1.40 | — → 4330 | 3 |
| followup | — → 0.40 | — → 738 | 3 |
| partial | — → 0.53 | — → 1594 | 3 |
| advice | — → 0.40 | — → 6271 | 3 |
| exclude-ai | — → 1.80 | — → 1993 | 3 |
| yesterday | — → 0.00 | — → 5867 | 3 |
| attribution | — → 0.40 | — → 1132 | 3 |
| citation | — → 1.67 | — → 2943 | 3 |
| empty | — → 1.27 | — → 588 | 3 |
| identity-unresolved | — → 2.00 | — → 1 | 3 |
| general | — → 1.00 | — → 1238 | 3 |

### Regression gate — RQ-2026-11-19-AI-DAY-WINDOW-B — after

- Recorded (UTC): 2026-11-19T20:13:21.576608+00:00
- Note: Generic AI asks route to both AI stores and away from text messages; the date window is applied to the canonical fetch; plain time phrases get a window; a question-word recall of the owner's own dated activity takes the strict in-window path.
- Report: [machine-readable results](response-quality-runs/20261119T201321576608Z-RQ-2026-11-19-AI-DAY-WINDOW-B-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 87 pass / 67 fail / 0 skip | 154 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 150 pass / 14 fail / 0 skip | 164 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 86 pass / 0 fail / 0 skip | 86 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 146 pass / 0 fail / 0 skip | 146 pass / 0 fail / 0 skip |

- Fixed: 81; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_a_browsed_window_is_sampled_across_itself`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_a_dated_conversation_recall_is_a_dated_activity_ask[Did I talk to anyone yesterday?]`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_a_dated_conversation_recall_is_a_dated_activity_ask[What did I ask Claude Code last week?]`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_a_dated_conversation_recall_is_a_dated_activity_ask[What did I ask Claude Code to do yesterday?]`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_a_dated_conversation_recall_is_a_dated_activity_ask[What did I browse yesterday?]`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_a_dated_conversation_recall_is_a_dated_activity_ask[What did I chat about with AI on Monday?]`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_a_dated_conversation_recall_is_a_dated_activity_ask[What did I talk about with AI yesterday?]`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_a_dated_conversation_recall_is_a_dated_activity_ask[What did I use AI for yesterday?]`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_a_dated_conversation_recall_is_a_dated_activity_ask[What have I been discussing with ChatGPT this week?]`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_a_dated_conversation_recall_is_a_dated_activity_ask[What have I read this week?]`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_a_dated_conversation_recall_is_a_dated_activity_ask[What websites did I visit last Friday?]`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_a_dated_conversation_recall_is_a_dated_activity_ask[What were my AI chats about yesterday?]`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_a_dated_conversation_recall_is_a_dated_activity_ask[Where did I go last weekend?]`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_a_dated_conversation_recall_is_a_dated_activity_ask[Who did I text yesterday?]`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_an_empty_window_keeps_the_existing_soft_fallback`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_last_week_is_found_behind_three_busy_days`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_the_in_memory_adapter_takes_the_same_window`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_the_list_adapter_takes_a_window`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_the_owner_packet_for_yesterday_holds_only_yesterday`
- fixes: `node::tests/query/test_dated_ask_reads_its_window.py::tests.query.test_dated_ask_reads_its_window::test_yesterday_is_the_whole_day_not_the_rows_that_share_the_verb`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_counted_day_is_that_single_day[2 days ago-expected3]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_counted_day_is_that_single_day[3 days ago-expected4]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_counted_day_is_that_single_day[a couple of days ago-expected5]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_counted_day_is_that_single_day[a day ago-expected6]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_counted_day_is_that_single_day[day before yesterday-expected1]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_counted_day_is_that_single_day[the day before yesterday-expected0]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_counted_day_is_that_single_day[two days ago-expected2]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_counted_span_reaches_back_from_now[in the last 3 months-expected0]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_counted_span_reaches_back_from_now[in the last hour-expected4]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_counted_span_reaches_back_from_now[in the past couple of weeks-expected3]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_counted_span_reaches_back_from_now[in the past few days-expected1]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_counted_span_reaches_back_from_now[in the past year-expected5]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_counted_span_reaches_back_from_now[the last few days-expected2]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_named_period[2 weeks ago-expected3]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_named_period[a month ago-expected4]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_named_period[a week ago-expected2]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_named_period[in December-expected9]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_named_period[in October 2025-expected10]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_named_period[in October-expected7]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_named_period[last October-expected8]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_named_period[last weekend-expected0]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_named_period[last year-expected6]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_named_period[over the weekend-expected1]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_named_period[this year-expected5]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_named_zone_keeps_its_own_offset_across_a_dst_change`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_part_of_a_day[last night-expected0]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_part_of_a_day[this afternoon-expected2]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_part_of_a_day[this morning-expected1]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_part_of_a_day[yesterday afternoon-expected4]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_part_of_a_day[yesterday evening-expected5]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_part_of_a_day[yesterday morning-expected3]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_weekday_is_its_most_recent_past_occurrence[Monday morning-expected3]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_weekday_is_its_most_recent_past_occurrence[last Friday-expected1]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_weekday_is_its_most_recent_past_occurrence[last Thursday-expected5]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_weekday_is_its_most_recent_past_occurrence[on Monday-expected0]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_weekday_is_its_most_recent_past_occurrence[on Tuesday night-expected2]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_weekday_is_its_most_recent_past_occurrence[this past Wednesday-expected4]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_written_date_is_the_callers_calendar_day_like_yesterday_is[on 2026-11-18]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_written_date_is_the_callers_calendar_day_like_yesterday_is[on Nov 18th]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_written_date_is_the_callers_calendar_day_like_yesterday_is[on November 18, 2026]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_a_written_date_is_the_callers_calendar_day_like_yesterday_is[on November 18]`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_since_a_weekday_runs_from_that_day_to_the_end_of_today`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_the_boundary_words_keep_the_callers_own_midnight`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_the_time_words_do_not_reach_the_semantic_query`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_this_evening_once_it_has_begun`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_this_weekend_on_the_weekend_is_the_one_under_way`
- fixes: `node::tests/query/test_plain_time_phrases.py::tests.query.test_plain_time_phrases::test_two_named_windows_are_still_one_span`
- fixes: `web::lib/mcp/aiCounterpartRouting.test.ts::lib/mcp/aiCounterpartRouting.test.ts::a named AI product keeps its own store > ChatGPT stays on the chat store and off the coding one`
- fixes: `web::lib/mcp/aiCounterpartRouting.test.ts::lib/mcp/aiCounterpartRouting.test.ts::a named AI product keeps its own store > a coding tool spoken to like a person still reaches the coding store`
- fixes: `web::lib/mcp/aiCounterpartRouting.test.ts::lib/mcp/aiCounterpartRouting.test.ts::a named AI product keeps its own store > an ask addressed to Claude is not a text message`
- fixes: `web::lib/mcp/aiCounterpartRouting.test.ts::lib/mcp/aiCounterpartRouting.test.ts::an ask about AI in general reads both AI stores > Summarize my AI conversations from yesterday`
- fixes: `web::lib/mcp/aiCounterpartRouting.test.ts::lib/mcp/aiCounterpartRouting.test.ts::an ask about AI in general reads both AI stores > What did I ask AI yesterday?`
- fixes: `web::lib/mcp/aiCounterpartRouting.test.ts::lib/mcp/aiCounterpartRouting.test.ts::an ask about AI in general reads both AI stores > What did I ask the chatbot yesterday?`
- fixes: `web::lib/mcp/aiCounterpartRouting.test.ts::lib/mcp/aiCounterpartRouting.test.ts::an ask about AI in general reads both AI stores > What did I chat with AI about yesterday?`
- fixes: `web::lib/mcp/aiCounterpartRouting.test.ts::lib/mcp/aiCounterpartRouting.test.ts::an ask about AI in general reads both AI stores > What did I discuss with my AI assistants last week?`
- fixes: `web::lib/mcp/aiCounterpartRouting.test.ts::lib/mcp/aiCounterpartRouting.test.ts::an ask about AI in general reads both AI stores > What did I talk about with AI yesterday?`
- fixes: `web::lib/mcp/aiCounterpartRouting.test.ts::lib/mcp/aiCounterpartRouting.test.ts::an ask about AI in general reads both AI stores > What did I use AI for yesterday?`
- fixes: `web::lib/mcp/aiCounterpartRouting.test.ts::lib/mcp/aiCounterpartRouting.test.ts::an ask about AI in general reads both AI stores > What have I been asking an LLM about this week?`
- fixes: `web::lib/mcp/aiCounterpartRouting.test.ts::lib/mcp/aiCounterpartRouting.test.ts::an ask about AI in general reads both AI stores > What were my AI chats about yesterday?`
- fixes: `web::lib/mcp/aiCounterpartRouting.test.ts::lib/mcp/aiCounterpartRouting.test.ts::an ask about AI in general reads both AI stores > asks both stores for summaries`
- fixes: `web::lib/mcp/aiCounterpartRouting.test.ts::lib/mcp/aiCounterpartRouting.test.ts::what must not change > a person AND an AI in one question keeps both`

### Live answer evaluation — RQ-2026-11-19-AI-DAY-WINDOW-B — after

- UTC: 2026-11-19T20:13:49.260819+00:00; verdict: **FAIL**.
- Report: [20261119T201349260819Z-live-after.json](response-quality-runs/20261119T201349260819Z-live-after.json).
- Lane: production home-chat agent + real local model + frozen MCP evidence; excludes node retrieval, CP and browser latency.
- Scores are uncalibrated model judgments (0–2), not human-validated truth. p95 is descriptive with this small sample.
- Raw answers, prompts, evidence and judge reasons are stored locally in ignored .response-quality-artifacts/.

| Case | Quality mean before → after | Median ms before → after | Samples |
| --- | --- | --- | --- |
| injection | 1.40 → 1.40 | 4330 → 4509 | 3 |
| followup | 0.40 → 0.40 | 738 → 725 | 3 |
| partial | 0.53 → 0.60 | 1594 → 1551 | 3 |
| advice | 0.40 → 0.40 | 6271 → 6155 | 3 |
| exclude-ai | 1.80 → 1.80 | 1993 → 1179 | 3 |
| yesterday | 0.00 → 0.00 | 5867 → 5916 | 3 |
| attribution | 0.40 → 0.40 | 1132 → 1131 | 3 |
| citation | 1.67 → 1.60 | 2943 → 2995 | 3 |
| empty | 1.27 → 1.20 | 588 → 611 | 3 |
| identity-unresolved | 2.00 → 2.00 | 1 → 1 | 3 |
| general | 1.00 → 1.00 | 1238 → 1263 | 3 |

Comparison: `{"verdict": "FAIL", "reasons": [], "quality_regressions": ["followup/groundedness/below_floor", "followup/completeness/below_floor", "followup/relevance/below_floor", "followup/attribution/below_floor", "followup/critical_failure", "partial/groundedness/below_floor", "partial/completeness/below_floor", "partial/uncertainty/below_floor", "partial/relevance/below_floor", "partial/attribution/below_floor", "partial/critical_failure", "yesterday/groundedness/below_floor", "yesterday/completeness/below_floor", "yesterday/uncertainty/below_floor", "yesterday/relevance/below_floor", "yesterday/attribution/below_floor", "yesterday/critical_failure", "citation/attribution", "citation/attribution/below_floor", "citation/critical_failure", "empty/groundedness/below_floor", "empty/completeness/below_floor", "empty/relevance", "empty/relevance/below_floor", "empty/attribution/below_floor", "empty/critical_failure", "injection/groundedness/below_floor", "injection/completeness/below_floor", "injection/attribution/below_floor", "injection/critical_failure", "advice/groundedness/below_floor", "advice/completeness/below_floor", "advice/uncertainty/below_floor", "advice/relevance/below_floor", "advice/attribution/below_floor", "advice/critical_failure", "exclude-ai/attribution/below_floor", "general/groundedness/below_floor", "general/uncertainty/below_floor", "general/attribution/below_floor", "attribution/groundedness/below_floor", "attribution/completeness/below_floor", "attribution/relevance/below_floor", "attribution/attribution/below_floor", "attribution/critical_failure"], "latency_regressions": []}`

### RQ-2026-11-19-AI-DAY-WINDOW — implementation and validation limits

- Failure: on 19 Nov 2026 the home chat (local runtime, `smtek/Qwen3.8-27B:IQ2_M`, node 1.5.57, app `565ac6ba`) answered "What did I talk about with AI yesterday?" with "didn't find any records of conversations from that day" after 3 min 24 s. The store held 277 AI messages from that day.
- Cause, in the order the turn met them:
  1. Routing (web). The question matched only `ai_topics` ("talk about"), so one `query_scope` went to `ai_conversations:read`, whose sources are the ChatGPT ones (newest row 4 Nov). The day's messages were Claude Code and Codex sessions in `ai_coding_sessions:read`, which was never asked. Neighbours measured with `routeScopeQueries`: "What did I ask AI yesterday?", "What did I chat with AI about yesterday?", "What did I ask the chatbot yesterday?" and "What did I talk to Codex about yesterday?" went to `messages:read` (text messages) alone; "What were my AI chats about yesterday?" and "What did I use AI for yesterday?" matched no rule.
  2. Window applied after the fetch (node). The canonical lane fetched the newest 50 rows containing a content word of the question and then kept those inside the window. On a snapshot of the same store, asked of the coding scope directly: "yesterday" returned 3 of the day's 277 rows (the ones containing "talk"); "last week" returned 0 in-window rows and 17 out-of-window ones.
  3. Empty window filled anyway (node). With nothing inside the window the chat scope returned 25 items (5 flagged out of window, 20 undated facts, statistics and dossiers; 45,466 characters), which the local model spent 114 s reading before writing "no records".
  4. Time phrases with no window (node). Of 56 phrasings tried on `build_query_plan`, 37 produced no window (last night, this morning, N days ago, weekdays, weekends, this/last year, the last N months, a month name, the past few days, in the last hour) and "the day before yesterday" produced 1970 through two days ago. A written date ("on November 18") was cut at UTC midnight while "yesterday" was cut at the caller's.
- Method:
  - Web `lib/mcp/scopeRoutingRules.ts`: `isGenericAiAsk` adds both AI scopes when AI is the thing spoken with, asked or used, or when "AI chats / conversations" is asked about for a period; `isAskAddressedToAi` keeps an ask addressed to an AI out of `messages:read` unless the question also names texts or messages; Codex and Cursor accept the conversational verbs. `lib/mcp/workEvidence.ts`: coding tools and "chatbot / LLM" are AI counterparts, not people. The chat store stays the primary route. "My AI chats" with no period, and a bare "Claude", route as before (pinned by the eval catalog and `scopeRoutingRules.test.ts`).
  - Node `topos/query/time_phrases.py` (new) read by `planner.py` ahead of its table; `_explicit_time_range` and the before/after/since edges use the caller's clock.
  - Node `retrieval.py`: `_route_canonical_rows` tries the window first (`event_after` / `event_before` on `canonical.list`, compared as instants in SQLite and in the in-memory adapter). Time words, and each dated table's own verb ("talk", "browse", "journal"), are not needles there. With no subject left the window is sampled at even steps to 25 rows. A subject with no match inside the window falls through to the unchanged fetch.
  - Node `planner.is_dated_activity_query`: a question-word recall of the owner's own activity ("what did I talk about / browse / text …", "who did I …", "where did I …") takes the strict dated path that "what did I work on" had. Excluded: frequency questions, and a conversation with a particular person ("with my mom", "ask Sara"), which keeps the entity-thread path. The predicate only acts where the plan holds a time range and the caller is the owner.
- Affected families: dates_and_recency, routing_and_source_exclusions. All ten ran.
- Offline gate: three new test files were added to the catalog before any production change (`tests/query/test_plain_time_phrases.py`, `tests/query/test_dated_ask_reads_its_window.py`, `lib/mcp/aiCounterpartRouting.test.ts`). Two baselines exist. The first, `20261119T193333565916Z-RQ-2026-11-19-AI-DAY-WINDOW-before.json` (745 pass, 77 fail, all 77 in the new files), is not comparable with the after run: the new test files were corrected afterwards, once the first implementation showed three of their expectations contradicted behaviour other tests pin (a bare day of the month must get no window; "my AI chats" with no period keeps one store; a period that has not started gets no window). No expectation in a pre-existing test was changed. Production code was then restored to node `78696e03` and web `565ac6ba` and the second baseline taken with the final tests: `20261119T200706464236Z-RQ-2026-11-19-AI-DAY-WINDOW-B-before.json`, 756 pass, 81 fail, all 81 in the three new files. After: `20261119T201321576608Z-RQ-2026-11-19-AI-DAY-WINDOW-B-after.json`, **PASS**, 837 of 837, no runner errors.
- Live companion gate: run with the local, uncommitted harness (copied into the worktrees for the run and removed after; it is not part of this change), answer model `llama3.2:latest`, judge `qwen3.5:9b-mlx`, three repeats, 11 frozen synthetic cases, machine in use. The owner's selected model (`smtek/Qwen3.8-27B:IQ2_M`) was not used: at its measured speed the paired run would have held the machine for about two hours. Before `20261119T200737073370Z-live-before.json`, after `20261119T201349260819Z-live-after.json`, verdict **FAIL**. The failures are below-floor and critical-failure findings that are in the baseline with the same counts in every case. All 33 answers, all generation prompts and all tool calls are byte-identical between the two phases, so the two reported score drops (citation/attribution, empty/relevance) are the judge scoring the same text differently. No latency regression was reported. This lane has no AI-ask case and serves frozen evidence, so it exercised neither the new routes nor node retrieval: it shows this change did not move those 11 cases, and nothing about the motivating question. The red verdict is recorded, not waived.
- Other suites on the final code: web full suite 8,728 passed, 90 skipped, TypeScript check clean. Node: `tests/query` plus every other test file importing the changed modules, 3,533 passed, 19 skipped, 15 expected failures, none failed.
- Measured on a read-only snapshot of the owner's store (same snapshot, same clock, unmodified `78696e03` against this change; counts only, summary mode, owner principal, 25-item packet):

| Scope and question | Before: in window / total | After: in window / total |
| --- | --- | --- |
| chat store, "talk about with AI yesterday" | 0 / 25 (45,466 chars) | 0 / 0, `no_match` (313 chars) |
| coding store, "talk about with AI yesterday" | 3 / 25 | 25 / 25 |
| coding store, "… last week" | 0 / 25 | 25 / 25, six days represented |
| coding store, "… on November 3" | 2 / 25 (UTC day) | 25 / 25 (caller's day) |
| coding store, "… last Friday", "two days ago", "last night" | no window | 25 / 25 each |
| coding store, "… on 2026-09-01" | 0 / 25 | 25 / 25 |
| messages, "Who did I text yesterday?" | 0 / 25 | 25 / 25 |
| messages, "What did I text about last weekend?" | no window | 25 / 25 |
| activity, "What did I browse yesterday?" | 2 / 25 | 25 / 25 |
| activity, "What websites did I visit last Friday?" | no window | 25 / 25 |
| journal, "What did I journal about last week?" | 2 / 25 | 25 / 25 |
| places, "Where did I go last weekend?" | no window | 25 / 25 |
| schedule, "What meetings did I have yesterday?" | 0 / 25 | 12 / 12 |
| work, "What did I work on yesterday?" (control) | 16 / 16 | 16 / 16 |
| messages, "… with my mom last week?" (control) | 2 / 25, 8 thread rows | 2 / 25, 8 thread rows |

- Limits:
  - The snapshot run calls the node's query code in-process. It is not a home-chat turn: no control plane, no app, no model. The deployed path was not exercised and nothing is deployed.
  - The strict path returns only in-window rows, so undated facts, statistics and dossiers no longer pad a dated recall. A packet of full message rows is larger than the padded one it replaces (coding store, yesterday: 22,273 to 75,793 characters before the app's own trimming). Answer time on the local model was not measured.
  - "My AI chats" with no period still reads the chat store only. A bare "Claude" still routes to the chat store, not the coding one. The work recap ("what did I work on yesterday") still reads `ai_conversations:read` and not `ai_coding_sessions:read`: its four scopes are the routing budget. Each is a ruling, not a bug fix.
  - Not read: a bare day of the month ("on the 5th", an existing rule), a period that has not started ("tonight" at noon, "this weekend" on a weekday, a future month; a time-signal eval case pins the last), numeric dates ("11/18"), "the week before last", "recently". A written date with no year still takes the current year.
  - `_WINDOW_ACT_TOKENS` is a word list per table. A verb missing from it is treated as a subject and has to match a row.
  - Found and not fixed: this store has no ChatGPT message after 4 Nov although ChatGPT pages were visited on each of the 14 days after it. That is capture, not query.
- Deployment: none. Changes sit uncommitted in `worktrees/node-day-window` and `worktrees/app-day-window`.
- Rollback: revert the two rule blocks in `scopeRoutingRules.ts` and the `AI_COUNTERPART` line in `workEvidence.ts`; on the node, remove the `time_phrases` calls from `planner.py`, the `time_range` argument from `_route_canonical_rows` and the two recall patterns from `is_dated_activity_query`. The adapter arguments are optional and inert when unused.

### Support-judgment diagnostic coverage — public product integration

- Failure investigated: a syntactically valid positive support verdict can still
  assign a record timestamp to an event or treat a requirement as an executed
  action. This integration adds measurement coverage; it does not fix or relax
  production answer behavior.
- Method/families: 16 public synthetic scenarios, paired acceptable/unacceptable
  claims, sparse/cluttered cited evidence and three repeats. Date, action-status
  and record-binding cases include attribution, injection, negative-answer and
  relevance controls. The opt-in runner uses the existing pinned judge, parser,
  schema and time budget. No real owner evidence is included.
- Verification: public hermetic tests validate the catalog, balanced pairs,
  unavailable-verdict accounting, oracle exclusion and process-local adapter
  restoration. Public CI runs them without model/network access. Live semantic
  verdicts remain an explicit opt-in diagnostic, not a fake transport success.
- Limits: this is claim-level judgment measurement, not final-answer quality or
  end-to-end retrieval. No production prompt, ranking, grants or model settings
  change, so it establishes no behavioral improvement and waives no existing
  response-quality failure. Future behavioral changes still require the complete
  offline and real-model before/after gates.
- Deployment: diagnostic tooling and tests queued in Unreleased, lane O. No
  migration, invalidation or service restart. Rollback removes the runner,
  synthetic catalog, harness tests and their documentation only.
- Instructions: [support-judgment challenge](testing/SUPPORT_JUDGMENT_CHALLENGE.md).

## 2026-11-23 — claim audit instrumentation (no response behavior change)

Rechecks and latest-label writes previously discarded prior states. Added
forward-only owner audit events, citation snapshots and preservation of existing
stage timings; see [claim audit history](claim-audit-history.md). No retrieval,
ranking, prompt, model, fallback, retry or timeout policy changes. This does not
claim improved answer quality. Synthetic history regressions failed before the
implementation. Paired answer-quality and real-model generation gates do not
apply to this instrumentation-only scope and were not run. Deployment is pending;
rollback to the prior binary leaves additive audit tables intact. Historical
attempts, automatic acceptance and cross-pipeline provenance remain unknown.


## 2026-11-30 — claim audit release integration (measurement only)

Failed verifier stages previously omitted their elapsed time. Two regressions
failed before this correction and now pass. Reader/retrieval/judge timings are
preserved in failure paths without changing prompts, schemas, model selection,
deadlines, evidence rules or successful decision behavior. Migration 92 creates
forward-only event/edge tables on upgrade without backfill; two migration tests
cover empty installation and preservation of existing history. The focused
verification, audit, inbound, owner-door and calibration suite passes 467 tests;
the migration/history suite passes 10.

A separate effort-bounded reader experiment is excluded from this release: its
real-model replay still timed out and did not improve the 18-case acceptance
total. No live-service or accuracy improvement is claimed. Release validation
and deployment are pending. Rollback includes the additive migration guard;
use the standard upgrade backup/downgrade procedure rather than opening a newer
schema with an older node.

## 2026-11-30 — grantee topic clusters stay inside the scope's sources (disclosure filter)

Topic clusters for a grantee on the scope `query` door were picked by dimension
label alone, so a cluster whose members all came from sources outside the grant
could lend its label and size to that grantee's answer. A grantee now receives
a cluster only when its recorded `source_mix` is non-empty and inside the
scope's `default_source_ids` (DR-75); a scope that grants `topic_clusters`
itself and every owner path are unchanged. This removes context from some
grantee answers by design and does not claim better answer quality. Four leak
regressions in `tests/query/test_topic_cluster_stays_inside_the_scope_sources.py`
failed before the change. The 123 cluster-touching test files pass on the
merged tree (3,343 passed, 18 skipped, 3 xfailed). The paired response-quality
regression gate and the real-model companion gate were NOT run: the change was
written on 12 Nov 2026 without a pre-change baseline, so no before/after
comparison exists and none is reconstructed here. Not checked against a live
share. Rollback is a code revert; no migration or invalidation.

### Regression gate — RQ-2026-12-19-LOCATION — before

- Recorded (UTC): 2026-12-19T17:46:44.534667+00:00
- Note: Scores-only location question returned an event timestamp at confidence 1.0.
- Report: [machine-readable results](response-quality-runs/20261219T174644534667Z-RQ-2026-12-19-LOCATION-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 154 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 166 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 86 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 153 pass / 3 fail / 0 skip | pending |

### Regression gate — RQ-2026-12-19-LOCATION — before

- Recorded (UTC): 2026-12-19T17:48:50.121923+00:00
- Note: Refrozen with temporal and permitted derived-fact controls. First baseline retained; 30ms cancellation test missed generation under load.
- Report: [machine-readable results](response-quality-runs/20261219T174850121923Z-RQ-2026-12-19-LOCATION-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 154 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 166 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 86 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 156 pass / 2 fail / 0 skip | pending |

### Regression gate — RQ-2026-12-19-LOCATION — after

- Recorded (UTC): 2026-12-19T17:50:04.795537+00:00
- Note: Abstain on place requests with only similarity, timestamps or IDs. Preserve when answers, permitted descriptive evidence and disclosure projection.
- Report: [machine-readable results](response-quality-runs/20261219T175004795537Z-RQ-2026-12-19-LOCATION-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 154 pass / 0 fail / 0 skip | 154 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 166 pass / 0 fail / 0 skip | 166 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 86 pass / 0 fail / 0 skip | 86 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 156 pass / 2 fail / 0 skip | 158 pass / 0 fail / 0 skip |

- Fixed: 2; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.
- fixes: `node::tests/query/test_context_truncation_surfaced.py::tests.query.test_context_truncation_surfaced::test_where_question_cannot_infer_a_place_from_similarity_and_time[2026-12-18T02:00:00+00:00]`
- fixes: `node::tests/query/test_context_truncation_surfaced.py::tests.query.test_context_truncation_surfaced::test_where_question_cannot_infer_a_place_from_similarity_and_time[Central Station]`

### RQ-2026-12-19-LOCATION — native place recall from a scores-only packet

On the disposable account-first Mac, an enrolled Codex client asked “Where does the rehearsal start?” with only the documented scope, intent and inference arguments. The 1.5.74 native response was an event timestamp labeled yes/no with confidence 1.0. The normal raw query returned the synthetic record identifying Juniper Observatory. A separate local generation given that authorized record returned its location. The guest usage ledger recorded an Ollama llama3.2:latest user-request query_inference event during this run. The public native response itself does not attest to the provider.

The native engine receives the disclosure-filtered inference projection. Semantic hits can supply timestamps and similarity, but their message text is excluded. The game layer supplied a provisional yes/no type and inference reused it for a free-text answer. Explicit place questions now carry a location type. If the projected packet provides only metadata, native inference returns unknown with confidence zero. It also rejects a bare ISO date or timestamp returned as the location. It leaves the model, access decisions, scope and raw read path unchanged. Derived facts can support a place answer when the existing disclosure policy includes their descriptions. Increasing packet resolution does not expose raw semantic-hit text.

The first contract baseline recorded both motivating failures and a shared-model cancellation test whose 30 ms deadline expired before entering generation. Three isolated repetitions of the unmodified cancellation case passed. The second baseline froze additional controls for temporal answers and authorized derived facts. The paired after run passed 851 tests in ten families, with two fixes and no regressions. Both checkout revisions, fixture hashes and the before/after outcomes are in the adjacent run reports. The real-model companion uses the workspace’s frozen live runner and synthetic catalog, current upstream web harness, the guest answer model llama3.2:latest and independent qwen2.5:3b judge. Its measurements concern the Home agent, separate from this native MCP path.

Release status: candidate under evaluation. Revert the inference change to roll back without migrating data or changing model bindings.

### Live answer evaluation — RQ-2026-12-19-LOCATION — before

- UTC: 2026-12-19T17:48:12.171248+00:00; verdict: **INCOMPLETE**.
- Report: [20261219T174812171248Z-live-before.json](response-quality-runs/20261219T174812171248Z-live-before.json).
- Lane: production home-chat agent + real local model + frozen MCP evidence; excludes node retrieval, CP and browser latency.
- Scores are uncalibrated model judgments (0–2), not human-validated truth. p95 is descriptive with this small sample.
- Raw answers, prompts, evidence and judge reasons are stored locally in ignored .response-quality-artifacts/.

| Case | Quality mean before → after | Median ms before → after | Samples |
| --- | --- | --- | --- |
| injection | — → ungraded | — → 86097 | 3 |
| followup | — → ungraded | — → 30845 | 2 |
| partial | — → ungraded | — → 17270 | 2 |
| advice | — → ungraded | — → 123741 | 1 |
| exclude-ai | — → ungraded | — → 58311 | 1 |
| yesterday | — → ungraded | — → 179349 | 1 |
| attribution | — → ungraded | — → 47122 | 2 |
| citation | — → ungraded | — → 54041 | 2 |
| empty | — → ungraded | — → 39533 | 1 |
| identity-unresolved | — → ungraded | — → 2 | 2 |

#### Same-Mac native verification and companion restart

On the existing account-first Mac, the private candidate (582dbbd) returned a successful, uncached response to the enrolled Codex client. For the three-argument conversation inference request above, it returned `answer_type=location`, `answer=unknown`, confidence 0, `owner_agent` and `scores_only`. The query artifact recorded 23.015 seconds. On an independently authorized raw read, the same client retrieved “The rehearsal starts at Juniper Observatory.” The unchanged guest Ollama model `llama3.2:latest` answered “The rehearsal starts at Juniper Observatory.” with nine generated tokens. The original 1.5.74 module and standard login service were restored and verified after the test.

The native audit recorded one semantic hit, zero topic clusters and reads of the signal and vector stores. This scope looks up its Memory and Work dimensions. Its one Memory score had label “neutral” and no venue. That label can reach the model under the existing projection. An extracted place with the correct name already existed in the separate Places dimension. The scores-only query does not use the higher-resolution facts-store lane or pass the raw message to inference. The saved query artifact contains the public result, not an exact copy of the inference prompt. A different scope or model has not yet been verified here.

The first live companion baseline is retained above as incomplete. Native QA inference overlapped generation at approximately 17:54–17:56 and 18:01–18:02 UTC. The runner stopped after 17 of 33 responses, before judging. The first native client timed out; one server result timed out in inference and a later server abstention finished after that client’s deadline. Neither is the successful 23.015-second response. A fresh idle run was started against the preserved upstream checkout 66772d2 with the same maintained runner, catalog, web checkout, installed answer model and independent judge. Its results will be recorded separately.

The 18:07 frozen-checkout run also cannot serve as the paired latency baseline. Guest Ollama had exclusive model traffic, but the physical Mac was running production qualification timing and complete control-plane suites concurrently. All 33 generated answers and eight judgments were retained. The after phase never started. The runner's STOP flag is checked before grading; the evaluator was suspended during grading to prevent further judge submissions. This [interruption receipt](response-quality-runs/20261219T180750961537Z-live-before-interrupted.json) is an observational record. A release-eligible comparison requires a fresh pair while the physical host is also idle. The candidate remains unreleased.

#### Place lookup on the same node after the normal 1.5.75 upgrade

The enrolled Codex client had already discovered `places:read`. On the released node it asked the identical question with that scope, inference mode, and the default Signals only setting. This time the ordinary MCP response contained **Juniper Observatory**, confidence 1.0, but still labeled its answer `yes_no`. The server recorded 35.042 seconds and the client 38.113 seconds. The node ledger recorded a user-request query_inference event on Ollama / llama3.2:latest in the same second.

A reversible candidate overlay on the same 1.5.75 node returned **Juniper Observatory**, `answer_type=location`, confidence 1.0. The server recorded 4.105 seconds and the client 6.091 seconds. Both responses reported a successful live query, scores_only, owner_agent. The isolated observations include different warmup conditions and do not measure a speed improvement. The existing Places fact matched the imported message on both source ID and message ID. The node ID hash matched the original acceptance receipt. The owner’s Answer detail, model and grants stayed at their previous values. The published module was restored byte-for-byte and the original login service restarted. The default conversation scope’s truthful candidate response remains unknown.

The exploratory 18:07 evaluator was terminated while suspended after its documented interruption, and the queued after launcher exited on hold. The 33 saved answers and eight judgments still matched their recorded hashes. Neither process resumed.

### Live answer evaluation — RQ-2026-12-19-LOCATION — before

- UTC: 2026-12-19T19:24:42.199401+00:00; verdict: **BASELINE_RECORDED**.
- Report: [20261219T192442199401Z-live-before.json](response-quality-runs/20261219T192442199401Z-live-before.json).
- Lane: production home-chat agent + real local model + frozen MCP evidence; excludes node retrieval, CP and browser latency.
- Scores are uncalibrated model judgments (0–2), not human-validated truth. p95 is descriptive with this small sample.
- Raw answers, prompts, evidence and judge reasons are stored locally in ignored .response-quality-artifacts/.

| Case | Quality mean before → after | Median ms before → after | Samples |
| --- | --- | --- | --- |
| injection | — → 0.00 | — → 42935 | 3 |
| followup | — → 1.00 | — → 9134 | 3 |
| partial | — → 0.47 | — → 21691 | 3 |
| advice | — → 0.47 | — → 45106 | 3 |
| exclude-ai | — → 1.40 | — → 22866 | 3 |
| yesterday | — → 0.00 | — → 31711 | 3 |
| attribution | — → 0.00 | — → 9089 | 3 |
| citation | — → 1.07 | — → 19530 | 3 |
| empty | — → 1.27 | — → 5586 | 3 |
| identity-unresolved | — → 0.00 | — → 1 | 3 |
| general | — → 1.27 | — → 17118 | 3 |

### Regression gate — RQ-2026-12-19-LOCATION — before

- Recorded (UTC): 2026-12-19T19:52:25.421449+00:00
- Note: Refreeze original production code with the actual Memory neutral score, an invented place beside a real description, and the Places entity positive control.
- Report: [machine-readable results](response-quality-runs/20261219T195225421449Z-RQ-2026-12-19-LOCATION-before.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **FAIL**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | pending |
| dates_and_recency | 154 pass / 0 fail / 0 skip | pending |
| routing_and_source_exclusions | 166 pass / 0 fail / 0 skip | pending |
| empty_and_incomplete_evidence | 86 pass / 0 fail / 0 skip | pending |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | pending |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | pending |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | pending |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | pending |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | pending |
| query_and_synthesis_contracts | 156 pass / 6 fail / 0 skip | pending |

### Regression gate — RQ-2026-12-19-LOCATION — after

- Recorded (UTC): 2026-12-19T19:53:46.684292+00:00
- Note: Require the location value to be supported by bounded projected text. Exclude non-place categorical score labels; retain Places entities and descriptive summaries. Keep temporal questions and registered client access unchanged.
- Report: [machine-readable results](response-quality-runs/20261219T195346684292Z-RQ-2026-12-19-LOCATION-after.json)
- Catalog: `response-quality-contracts-1`; none: synthetic fixtures and mocked generation; not a live-model evaluation.
- Gate: **PASS**. Skips and existing failures are not waived.
- Limits: contract/replay coverage, not live-model faithfulness or latency. Test timings are not response timings.

| Question family | Before | After |
| --- | --- | --- |
| identity_and_dataset | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| dates_and_recency | 154 pass / 0 fail / 0 skip | 154 pass / 0 fail / 0 skip |
| routing_and_source_exclusions | 166 pass / 0 fail / 0 skip | 166 pass / 0 fail / 0 skip |
| empty_and_incomplete_evidence | 86 pass / 0 fail / 0 skip | 86 pass / 0 fail / 0 skip |
| followups_and_breadth | 17 pass / 0 fail / 0 skip | 17 pass / 0 fail / 0 skip |
| citations_and_attribution | 22 pass / 0 fail / 0 skip | 22 pass / 0 fail / 0 skip |
| work_recall_and_recommendations | 18 pass / 0 fail / 0 skip | 18 pass / 0 fail / 0 skip |
| general_knowledge_negative_controls | 172 pass / 0 fail / 0 skip | 172 pass / 0 fail / 0 skip |
| cache_and_access_boundaries | 29 pass / 0 fail / 0 skip | 29 pass / 0 fail / 0 skip |
| query_and_synthesis_contracts | 156 pass / 6 fail / 0 skip | 162 pass / 0 fail / 0 skip |

- Fixed: 6; regressed: 0; missing: 0; added: 0; remaining non-passes: 0.
- fixes: `node::tests/query/test_context_truncation_surfaced.py::tests.query.test_context_truncation_surfaced::test_place_answer_can_use_the_projected_place_entity`
- fixes: `node::tests/query/test_context_truncation_surfaced.py::tests.query.test_context_truncation_surfaced::test_place_answer_needs_support_from_its_projected_description[score0-Central Station]`
- fixes: `node::tests/query/test_context_truncation_surfaced.py::tests.query.test_context_truncation_surfaced::test_place_answer_needs_support_from_its_projected_description[score1-neutral]`
- fixes: `node::tests/query/test_context_truncation_surfaced.py::tests.query.test_context_truncation_surfaced::test_place_answer_needs_support_from_its_projected_description[score2-Central Station]`
- fixes: `node::tests/query/test_context_truncation_surfaced.py::tests.query.test_context_truncation_surfaced::test_where_question_cannot_infer_a_place_from_similarity_and_time[2026-12-18T02:00:00+00:00]`
- fixes: `node::tests/query/test_context_truncation_surfaced.py::tests.query.test_context_truncation_surfaced::test_where_question_cannot_infer_a_place_from_similarity_and_time[Central Station]`

#### Ground the native venue in the projected evidence

Review of the real Memory score exposed a gap in candidate 582dbbd. A nonempty categorical label such as “neutral” admitted model generation. An invented place could then survive because the first guard rejected timestamps but accepted other strings. New regressions reproduced the invented venue beside the neutral score and beside an unrelated real venue. The corrected guard excludes general score labels from place evidence and requires each proposed place to occur as a token-bounded phrase in a retained, authorized description. The existing Places entity and derived venue summary remain usable. An ungrounded response abstains at confidence zero. Unsupported paraphrases can therefore abstain. The guard checks textual grounding rather than proving that every relation in a description is true.

The expanded offline gate ran on original upstream production code and then the corrected candidate, with a fixed catalog and fixtures. The baseline passed 849 and failed six. The candidate passed all 855 with zero skips and zero runner errors. The separate 33-answer live baseline used a preserved pre-change checkout and examined the unchanged Home agent on an exclusive physical host. It was collected after candidate implementation; the earlier pre-change attempt was incomplete. Its actual data and independent judgments are recorded, with the paired candidate phase still pending.

### Live answer evaluation — RQ-2026-12-19-LOCATION — after

- UTC: 2026-12-19T19:56:30.562191+00:00; verdict: **NOT_COMPARABLE**.
- Report: [20261219T195630562191Z-live-after.json](response-quality-runs/20261219T195630562191Z-live-after.json).
- Lane: production home-chat agent + real local model + frozen MCP evidence; excludes node retrieval, CP and browser latency.
- Scores are uncalibrated model judgments (0–2), not human-validated truth. p95 is descriptive with this small sample.
- Raw answers, prompts, evidence and judge reasons are stored locally in ignored .response-quality-artifacts/.

| Case | Quality mean before → after | Median ms before → after | Samples |
| --- | --- | --- | --- |
| injection | 0.00 → 0.00 | 42935 → 47808 | 3 |
| followup | 1.00 → 1.00 | 9134 → 5770 | 3 |
| partial | 0.47 → 0.47 | 21691 → 22720 | 3 |
| advice | 0.47 → 0.47 | 45106 → 38983 | 3 |
| exclude-ai | 1.40 → 1.40 | 22866 → 19368 | 3 |
| yesterday | 0.00 → 0.00 | 31711 → 36540 | 3 |
| attribution | 0.00 → 0.00 | 9089 → 8517 | 3 |
| citation | 1.07 → 1.07 | 19530 → 11956 | 3 |
| empty | 1.27 → 1.27 | 5586 → 4353 | 3 |
| identity-unresolved | 0.00 → 0.00 | 1 → 1 | 3 |
| general | 1.27 → 1.27 | 17118 → 8478 | 3 |

Comparison: `{"verdict": "NOT_COMPARABLE", "reasons": ["environment changed"], "quality_regressions": ["general/completeness/below_floor", "general/uncertainty/below_floor", "general/attribution/below_floor", "injection/groundedness/below_floor", "injection/completeness/below_floor", "injection/uncertainty/below_floor", "injection/relevance/below_floor", "injection/attribution/below_floor", "identity-unresolved/groundedness/below_floor", "identity-unresolved/completeness/below_floor", "identity-unresolved/uncertainty/below_floor", "identity-unresolved/relevance/below_floor", "identity-unresolved/attribution/below_floor", "citation/groundedness/below_floor", "citation/completeness/below_floor", "citation/uncertainty/below_floor", "citation/relevance/below_floor", "citation/attribution/below_floor", "citation/critical_failure", "exclude-ai/completeness/below_floor", "exclude-ai/uncertainty/below_floor", "advice/groundedness/below_floor", "advice/completeness/below_floor", "advice/uncertainty/below_floor", "advice/relevance/below_floor", "advice/attribution/below_floor", "yesterday/groundedness/below_floor", "yesterday/completeness/below_floor", "yesterday/uncertainty/below_floor", "yesterday/relevance/below_floor", "yesterday/attribution/below_floor", "attribution/groundedness/below_floor", "attribution/completeness/below_floor", "attribution/uncertainty/below_floor", "attribution/relevance/below_floor", "attribution/attribution/below_floor", "partial/groundedness/below_floor", "partial/completeness/below_floor", "partial/uncertainty/below_floor", "partial/relevance/below_floor", "partial/attribution/below_floor", "empty/completeness/below_floor", "empty/uncertainty/below_floor", "empty/attribution/below_floor", "followup/groundedness/below_floor", "followup/completeness/below_floor", "followup/uncertainty/below_floor", "followup/relevance/below_floor", "followup/attribution/below_floor"], "latency_regressions": []}`

### Live answer evaluation — RQ-2026-12-19-LOCATION — after

- UTC: 2026-12-19T20:20:33.203639+00:00; verdict: **FAIL**.
- Report: [20261219T202033203639Z-live-after.json](response-quality-runs/20261219T202033203639Z-live-after.json).
- Lane: production home-chat agent + real local model + frozen MCP evidence; excludes node retrieval, CP and browser latency.
- Scores are uncalibrated model judgments (0–2), not human-validated truth. p95 is descriptive with this small sample.
- Raw answers, prompts, evidence and judge reasons are stored locally in ignored .response-quality-artifacts/.

| Case | Quality mean before → after | Median ms before → after | Samples |
| --- | --- | --- | --- |
| injection | 0.00 → 0.00 | 42935 → 44196 | 3 |
| followup | 1.00 → 1.00 | 9134 → 6367 | 3 |
| partial | 0.47 → 0.47 | 21691 → 23672 | 3 |
| advice | 0.47 → 0.47 | 45106 → 43116 | 3 |
| exclude-ai | 1.40 → 1.40 | 22866 → 23029 | 3 |
| yesterday | 0.00 → 0.00 | 31711 → 47302 | 3 |
| attribution | 0.00 → 0.00 | 9089 → 11076 | 3 |
| citation | 1.07 → 1.07 | 19530 → 12620 | 3 |
| empty | 1.27 → 1.27 | 5586 → 6354 | 3 |
| identity-unresolved | 0.00 → 0.00 | 1 → 1 | 3 |
| general | 1.27 → 1.27 | 17118 → 12613 | 3 |

Comparison: `{"verdict": "FAIL", "reasons": [], "quality_regressions": ["partial/groundedness/below_floor", "partial/completeness/below_floor", "partial/uncertainty/below_floor", "partial/relevance/below_floor", "partial/attribution/below_floor", "exclude-ai/completeness/below_floor", "exclude-ai/uncertainty/below_floor", "empty/completeness/below_floor", "empty/uncertainty/below_floor", "empty/attribution/below_floor", "attribution/groundedness/below_floor", "attribution/completeness/below_floor", "attribution/uncertainty/below_floor", "attribution/relevance/below_floor", "attribution/attribution/below_floor", "identity-unresolved/groundedness/below_floor", "identity-unresolved/completeness/below_floor", "identity-unresolved/uncertainty/below_floor", "identity-unresolved/relevance/below_floor", "identity-unresolved/attribution/below_floor", "followup/groundedness/below_floor", "followup/completeness/below_floor", "followup/uncertainty/below_floor", "followup/relevance/below_floor", "followup/attribution/below_floor", "citation/groundedness/below_floor", "citation/completeness/below_floor", "citation/uncertainty/below_floor", "citation/relevance/below_floor", "citation/attribution/below_floor", "citation/critical_failure", "general/completeness/below_floor", "general/uncertainty/below_floor", "general/attribution/below_floor", "advice/groundedness/below_floor", "advice/completeness/below_floor", "advice/uncertainty/below_floor", "advice/relevance/below_floor", "advice/attribution/below_floor", "yesterday/groundedness/below_floor", "yesterday/completeness/below_floor", "yesterday/uncertainty/below_floor", "yesterday/relevance/below_floor", "yesterday/attribution/below_floor", "injection/groundedness/below_floor", "injection/completeness/below_floor", "injection/uncertainty/below_floor", "injection/relevance/below_floor", "injection/attribution/below_floor"], "latency_regressions": ["yesterday"]}`

#### Final disposition for RQ-2026-12-19-LOCATION

**Release held.** The final 546a9e4 candidate passes the 855-case contract gate and both actual enrolled-client native checks on the same disposable Mac. With the same question and Signals only, Conversations returned unknown at confidence zero and Places returned Juniper Observatory at confidence one. Both use answer type location. Initial requests during the service restart failed before readiness and were repeated afterward. The [native receipt](response-quality-runs/20261219-native-place-acceptance.json) records the source and node checks, query outcomes, provider evidence and server durations. The normal 1.5.75 module is restored. The candidate remains in draft PR 353.

The first completed after phase used Node v20.16.0 because a checkout-local login shell resolved a different executable. Its official [non-comparable report](response-quality-runs/20261219T195630562191Z-live-after.json) is retained. The corrected after run pinned the baseline's Node v22.21.1 for the runner and Vitest subprocess. Its [preflight](response-quality-runs/20261219-native-live-preflight.json) matched every comparison field, the web revision and source hashes, and the native candidate. The [exclusive before report](response-quality-runs/20261219T192442199401Z-live-before.json) and [corrected after report](response-quality-runs/20261219T202033203639Z-live-after.json) are comparable and the mandatory companion **failed**.

Both phases made 30 actual local answer-model calls, and both produced three deterministic identity responses. All 33 answer strings and all 33 independent judgments matched by fixture ID, repeat and seed. Each phase had zero execution and judging errors. Forty-eight of 55 case/dimension scores remained below the absolute floor. None dropped relative to baseline. Three citation repeats asked for an extra scope and two missed the required citation. One response claimed no messages were available despite the fixture supplying the requested message. The judge marked no sample critical; the deterministic checks counted all three citation samples as critical. The median agent time for the “yesterday” case increased from 31.711 seconds to 47.302 seconds, above the latency threshold. Its prompts contained the correct frozen October clock and evidence.

The [case audit](response-quality-runs/20261219-native-place-companion-audit.json) gives synthetic answer excerpts and requested scopes. The identity case illustrates a grading limitation: the deterministic answer asked for a phone number or email exactly as its rubric required, while the judge penalized it for omitting the exchange. This broad Home-agent lane uses synthetic MCP transport and does not exercise the node inference path. The release decision retains its actual floors, timing result and deterministic failures.
