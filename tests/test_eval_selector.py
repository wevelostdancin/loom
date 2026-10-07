"""T13: offline selector eval harness — the real case set must pass the gate.

Runs the same logic as ``benchmarks/eval_selector/run_eval.py`` (imported by
path — ``benchmarks/`` is not a package) against the real ``pipelines/``
registry. Fully offline: the eval uses ``build_candidates`` (keyword ranking),
no LLM.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
EVAL_SCRIPT = REPO_ROOT / "benchmarks" / "eval_selector" / "run_eval.py"


def _load_run_eval():
    spec = importlib.util.spec_from_file_location("loom_eval_selector_run_eval", EVAL_SCRIPT)
    assert spec is not None and spec.loader is not None  # developer invariant: script exists
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_eval_cases_pass_accuracy_gate() -> None:
    run_eval = _load_run_eval()

    cases = run_eval.load_cases(run_eval.CASES_DIR)
    assert 20 <= len(cases) <= 30

    index = run_eval.RegistryIndex(run_eval.DEFAULT_REGISTRY)
    correct, _results = run_eval.evaluate(cases, index)

    assert correct / len(cases) >= run_eval.DEFAULT_THRESHOLD
