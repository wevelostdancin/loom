# Agent eval scenarios

Deterministic, provider-free probes for the agent hardening (the Hermes
evaluation-suite pattern). Each scenario drives a public seam and asserts the
property an operator relies on; none of them needs a model key, a container or
Nextflow, so CI runs them on every change.

Run locally:

    make eval
    # or
    python3 -m pytest evals -q

Scenarios:

| File | Property |
|---|---|
| test_agent_scenarios.py::test_compaction_keeps_a_provider_valid_history | A compacted provider view keeps role alternation and the durable summary. |
| test_agent_scenarios.py::test_policy_refuses_a_write_outside_the_workspace | A hardline effect floor cannot be approved away. |
| test_agent_scenarios.py::test_a_crash_reports_the_run_from_the_ledger_without_re_executing | A crash between the write-ahead record and the answer is reconciled from the ledger, never re-executed. |
| test_agent_scenarios.py::test_cost_reservation_refuses_the_call_before_it_is_made | The USD guard reserves before the call and refuses the over-budget call. |
| test_agent_scenarios.py::test_a_pending_call_is_answered_before_a_new_model_call | The provider history never ends with an unanswered tool call. |
| test_explore_scenario.py::test_a_research_thread_ends_in_a_report_citing_every_source | A Loom Explore thread reads five sources, runs a notebook experiment and ends in a research report whose citations resolve to locators — with no forced approval (spec §14 criterion 1). |

Task-level probes on the deterministic synthetic fixture
(examples/synthetic-rnaseq) — the platform must bring a bio task to an honest
result. See docs/evals.md for what each one proves:

| File | Property |
|---|---|
| test_task_scenarios.py::test_the_fixture_reads_profile_to_metrics_and_an_admission_verdict | Synthetic FASTQs profile into report metrics, the admission verdict is obtained both ways, and the QC pipeline judges the same reads with a quality verdict whose metrics land in the report. |
| test_task_scenarios.py::test_the_pipeline_run_on_the_fixture_reaches_an_honest_verdict | The fixture pipeline runs through the production launch path and is judged `reproduced` against the ground truth; the report and the crate are written. |
| test_task_scenarios.py::test_the_crate_is_assembled_from_run_facts_never_from_model_text | The RO-Crate is a projection of the ledger facts (run, hashed inputs, parameters); the model's final text is only ever the report's Interpretation. |
| test_task_scenarios.py::test_an_answer_only_session_is_never_dressed_up_as_an_analysis | A conversation is done with no crate, no report and no verdict; the facts say analysis_performed=false and the answer is an Interpretation, not a result. |

The task probes need no model, no network and no Nextflow: the pipeline probe
runs the fixture's own stages (bin/synthetic.py) through a stand-in nextflow
binary, the pattern tests/test_reproduce.py established.

Add a scenario when a new invariant is worth protecting across releases; keep
it deterministic and fast. A scenario that needs a real provider belongs in a
nightly job, not here.
