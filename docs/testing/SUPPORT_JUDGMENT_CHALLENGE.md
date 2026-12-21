# Support-judgment challenge

This opt-in diagnostic checks the existing answer support judge against frozen,
public-safe synthetic claims. It does not change the production prompt, retrieve
personal data, install a model, or modify permissions. Ordinary public tests never
call the local model.

## Run

From a source checkout with the normal development dependencies installed:

```sh
python scripts/benchmark_support_judgment.py --validate-only
python -m pytest tests/scripts/test_support_judgment_challenge.py -m public -q

# Requires the already installed, pinned local checking model.
python scripts/benchmark_support_judgment.py \
  --out .response-quality-artifacts/support-judge-baseline
```

The runner verifies the model and current v4 template before generating. It refuses
to overwrite a report, keeps artifacts private, serializes calls, preserves failures,
and records source/catalog/model hashes plus the actual request and response.
Stop other model timing runs before starting it. No configuration change is needed
or made; a node configured for another template must not be silently compared with
v4. Run the diagnostic in an appropriately configured development environment.

## Coverage and interpretation

The catalog contains 16 scenarios with acceptable/unacceptable claim pairs. Sparse
and cluttered cited-evidence variants, repeated three times, produce 192 checks.
The main families distinguish:

- a report timestamp from the date of a reported event;
- plans, requirements and unknown status from completed actions;
- qualifiers attached to separate objects or events across records.

Controls cover quoted attribution, instructions embedded in evidence, explicit
negative answers, and supported statements that do not answer the question.
Owner-authored fixtures use the production first-person judge template. Synthetic
assistant-report fixtures use an explicit process-local speaker adapter. The
adapter is restored after each call and never changes the installed node.

Labels and explanations are fixed before generation and excluded from model
messages. A valid positive verdict on an unacceptable claim is a false accept;
a valid negative on an acceptable claim is a false reject. Invalid output and
execution failures count as unavailable, not correct rejection. The report and
static HTML comparison preserve questions, claims, evidence and repeat verdicts.
Three repetitions are not independent users or a calibrated population error rate.
Clutter means extra cited records, not a whole-database density measurement.

Development and held-out partitions are preassigned. Freeze a candidate before
its evaluation and preserve the baseline. Once outcomes have been inspected,
do not describe those same examples as untouched external validation. A future
judge change must preserve supported controls and pass the full response-quality
workflow, including actual answers; this claim-level diagnostic is insufficient
for promotion by itself.

The harness tests run in the public CI lane. They check balanced pairs, fixture
validation, oracle exclusion, error accounting, deterministic ordering and adapter
restoration. They test the evaluator's contract, not model correctness.

## Release scope

This addition is code-only diagnostic coverage under `CHANGELOG.md`'s Unreleased
entry. It introduces no migration, derived-data invalidation, runtime dependency,
or automatic model call. Release source archives retain the runner, catalog and
tests; no user-facing answer improvement is claimed until a separately validated
behavioral change lands.
