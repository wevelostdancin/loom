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
its docstring says what a failure means. The suite covers two layers —
agent-hardening invariants (`test_agent_scenarios.py`) and task-level
scientific scenarios on the deterministic synthetic fixture
(`examples/synthetic-rnaseq`, `test_task_scenarios.py`).

## Task-level probes (test_task_scenarios.py)

| Probe | What it proves |
|---|---|
| `test_the_fixture_reads_profile_to_metrics_and_an_admission_verdict` | Synthetic FASTQs are profiled before any compute: the report carries the read metrics (read length, Q30, GC, duplication), the admission verdict is obtained in both directions (a six-sample study asks; a single sample is admitted), and the platform's QC pipeline judges the same reads with a `qc_pass` quality verdict whose metrics appear in the report. |
| `test_the_pipeline_run_on_the_fixture_reaches_an_honest_verdict` | The fixture pipeline runs through the production `reproduce` driver (validate → run → judge → evidence) and is judged `reproduced` against `expected/`: DE-gene overlap 1.0 and log2FC correlation above the 0.9 bar. The verdict is honest only because the run computes the tables from the FASTQs — a stand-in nextflow binary executes the fixture's own stages (`bin/synthetic.py`), never copies `expected/`. The report and the RO-Crate are written by the shipping finalization. |
| `test_the_crate_is_assembled_from_run_facts_never_from_model_text` | The RO-Crate is a projection of durable evidence: the run record, the sha256-hashed inputs (samplesheet, reference) and the parameters come from the write-ahead ledger, and the same run database rebuilds an identical facts document. The model's final text has no channel into the crate — planted as an interpretation, it appears only under the report's Interpretation section. |
| `test_an_answer_only_session_is_never_dressed_up_as_an_analysis` | A session where the model only answers (no plan, no run) finishes as a conversation: no crate, no report and no verdict are produced, the facts record `analysis_performed=false`, and the final text is an Interpretation — never a claimed analysis. |

## Conventions

- A probe drives a public seam and asserts the property an operator relies
  on; it never asserts implementation details of one function.
- Models are scripted or absent. The pipeline probe's only stand-in is the
  nextflow binary (`FAKE_NEXTFLOW`), which runs the fixture's deterministic
  stages so outputs are computed, not canned.
- `evals/conftest.py` isolates ambient `LOOM_*` configuration and provider
  credentials, so the probes build their own `LoomConfig` deterministically.
