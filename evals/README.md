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

Add a scenario when a new invariant is worth protecting across releases; keep
it deterministic and fast. A scenario that needs a real provider belongs in a
nightly job, not here.
