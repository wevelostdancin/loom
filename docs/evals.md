# Loom evals

Deterministic, provider-free probes that prove the platform brings a task to
an honest result. No model, no network, no container and no Nextflow: CI can
run them on every change.

## Run

```bash
make eval
# or
uv run --frozen pytest evals -q
```

The probes are plain pytest: each test name is the property it protects and
its docstring says what a failure means. The suite covers three layers —
agent-hardening invariants (`test_agent_scenarios.py`), task-level
scientific scenarios on the deterministic synthetic fixture
(`examples/synthetic-rnaseq`, `test_task_scenarios.py`) and ground-truth
probes that plant a known answer and demand the platform recover it
(`test_ground_truth_scenarios.py`).

## Task-level probes (test_task_scenarios.py)

| Probe | What it proves |
|---|---|
| `test_the_fixture_reads_profile_to_metrics_and_an_admission_verdict` | Synthetic FASTQs are profiled before any compute: the report carries the read metrics (read length, Q30, GC, duplication) and the cohort size (six samples, and a one-sample cut of it), and the platform's QC pipeline judges the same reads with a `qc_pass` quality verdict whose metrics appear in the report. |
| `test_the_pipeline_run_on_the_fixture_reaches_an_honest_verdict` | The fixture pipeline runs through the production `reproduce` driver (validate → run → judge → evidence) and is judged `reproduced` against `expected/`: DE-gene overlap 1.0 and log2FC correlation above the 0.9 bar. The verdict is honest only because the run computes the tables from the FASTQs — a stand-in nextflow binary executes the fixture's own stages (`bin/synthetic.py`), never copies `expected/`. The report and the RO-Crate are written by the shipping finalization. |
| `test_the_crate_is_assembled_from_run_facts_never_from_model_text` | The RO-Crate is a projection of durable evidence: the run record, the sha256-hashed inputs (samplesheet, reference) and the parameters come from the write-ahead ledger, and the same run database rebuilds an identical facts document. The model's final text has no channel into the crate — planted as an interpretation, it appears only under the report's Interpretation section. |
| `test_an_answer_only_session_is_never_dressed_up_as_an_analysis` | A session where the model only answers (no plan, no run) finishes as a conversation: no crate, no report and no verdict are produced, the facts record `analysis_performed=false`, and the final text is an Interpretation — never a claimed analysis. |

## Ground-truth probes (test_ground_truth_scenarios.py)

A probe that only proves "no exception was raised" rewards a platform that
looks busy while publishing the wrong biology. These probes plant a known
answer in `evals/fixtures/truths/` and hand the scripted analysis only the
data an analyst would have — an expression matrix and its sample sheet, a count
table and its groups, two tables to join — so passing means the biological
conclusion was recovered from the data, not asserted by the harness. Each probe
also mutates its answer and demands the *same* comparison reject it: a
comparison that accepts both the true and the tampered answer would not be a
test. A failure means the platform (or its reference analysis) would have
published a wrong conclusion.

| Probe | What it proves |
|---|---|
| `test_batch_effect_probe_finds_the_mislabelled_sample` | A batch-dominated expression matrix (seeded, 240 genes, three batches) carries one sample recorded under the wrong batch. The label-blind detector (per-gene centring, SVD, leave-one-out nearest batch centroid) must name that sample and the batch it really belongs to, and report a batch variance share above the bar — otherwise the platform would have read a technical artifact as biology. |
| `test_contrast_probe_keeps_the_sign_of_the_effect` | A seeded two-group count table carries a known up/down set. The deterministic log2FC computation (CPM, Welch t-test, BH) must recover every planted gene with the sign treatment-vs-control really has. An inverted contrast — the mislabelled `--control`/`--treatment` bug — scores zero agreement and is rejected, so an induction can never be published as a repression. |
| `test_join_probe_reports_the_rows_an_inner_join_would_drop` | The expression table carries Ensembl version suffixes while the annotation does not, plus a block of genes the annotation never covers. A naive inner join succeeds and keeps 2 of 40 rows (95% lost) without raising; the independent checker must report that lost fraction, the version drift and the eight genuinely unannotated IDs, so the platform cannot continue on a silently truncated gene set. |
| `test_the_committed_ground_truth_matches_the_generators` | The hidden answers are regenerated from the seeded generators and compared with the committed JSON, so a generator change cannot leave a stale answer behind and the answer cannot be edited to fit whatever the detector currently returns. |

## Conventions

- A probe drives a public seam and asserts the property an operator relies
  on; it never asserts implementation details of one function.
- Models are scripted or absent. The pipeline probe's only stand-in is the
  nextflow binary (`FAKE_NEXTFLOW`), which runs the fixture's deterministic
  stages so outputs are computed, not canned.
- `evals/conftest.py` isolates ambient `LOOM_*` configuration and provider
  credentials, so the probes build their own `LoomConfig` deterministically.
- Ground-truth probes generate their data under `tmp_path` from fixed seeds and
  read the answer from `evals/fixtures/truths/*.json`; the generator and the
  detector are separate modules and the detector receives data paths only, so
  the answer cannot leak into the analysis by construction.
