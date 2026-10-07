"""Offline selector accuracy eval (T13, WP9).

Runs the keyword-based fallback selector —
[build_candidates](loom/selector/fallback.py) — over YAML task → pipeline
cases and gates on top-1 accuracy. This is the OFFLINE path of the selector:
[select_pipeline](loom/selector/classifier.py) returns exactly this ranking
as its top-3 ``candidates`` when the LLM is not confident, so no LLM and no
network access is involved.

Case format — one YAML file per case under ``benchmarks/eval_selector/cases/``:

    task: "Run differential expression on my rice RNA-seq fastq reads."
    expected_pipeline: rnaseq-de-rice

``expected_pipeline`` is what the offline selector can actually achieve
(verified locally); the metric is top-1: ``candidates[0] == expected_pipeline``.

Usage (from the repo root):

    .venv/bin/python benchmarks/eval_selector/run_eval.py [--threshold 0.8]

Exit codes:
    0 — accuracy >= threshold and the case count is within [MIN_CASES, MAX_CASES];
    1 — gate failed (accuracy below threshold, wrong case count, or a malformed
        case file).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

# Standalone script: make the repo root importable regardless of the caller's cwd.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from loom.registry.index import RegistryIndex
from loom.selector import build_candidates

REPO_ROOT = Path(__file__).resolve().parents[2]
CASES_DIR = Path(__file__).resolve().parent / "cases"
DEFAULT_REGISTRY = REPO_ROOT / "pipelines"
DEFAULT_THRESHOLD = 0.8
MIN_CASES = 20
MAX_CASES = 30


def load_cases(cases_dir: Path) -> list[dict]:
    """Load all ``*.yaml`` cases from ``cases_dir`` (sorted by filename).

    Args:
        cases_dir: Directory containing one YAML file per eval case.

    Returns:
        List of ``{"file", "task", "expected"}`` dicts, one per case.

    Raises:
        ValueError: A case file is not a mapping with the required keys.

    """
    cases: list[dict] = []
    for yaml_path in sorted(cases_dir.glob("*.yaml")):
        raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or "task" not in raw or "expected_pipeline" not in raw:
            raise ValueError(
                f"{yaml_path}: case must be a mapping with 'task' and 'expected_pipeline'"
            )
        cases.append(
            {
                "file": yaml_path.name,
                "task": str(raw["task"]),
                "expected": str(raw["expected_pipeline"]),
            }
        )
    return cases


def evaluate(cases: list[dict], index: RegistryIndex) -> tuple[int, list[tuple]]:
    """Run the offline selector on every case and score top-1 hits.

    Args:
        cases: Cases as returned by :func:`load_cases`.
        index: Registry index built from the real ``pipelines/`` directory.

    Returns:
        ``(correct, results)`` where ``results`` is a list of
        ``(case, candidates, hit)`` tuples.

    """
    correct = 0
    results: list[tuple] = []
    for case in cases:
        candidates = build_candidates(case["task"], index)
        hit = bool(candidates) and candidates[0] == case["expected"]
        correct += hit
        results.append((case, candidates, hit))
    return correct, results


def main(argv: list[str] | None = None) -> int:
    """Run the eval gate: print per-case results and the accuracy verdict."""
    parser = argparse.ArgumentParser(
        description="Offline selector accuracy eval (top-1 of build_candidates)."
    )
    parser.add_argument("--cases-dir", type=Path, default=CASES_DIR)
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    args = parser.parse_args(argv)

    try:
        cases = load_cases(args.cases_dir)
    except ValueError as exc:
        print(f"FAIL: {exc}")
        return 1
    if not MIN_CASES <= len(cases) <= MAX_CASES:
        print(
            f"FAIL: expected {MIN_CASES}-{MAX_CASES} cases, found {len(cases)} in {args.cases_dir}"
        )
        return 1

    index = RegistryIndex(args.registry)
    correct, results = evaluate(cases, index)
    for case, candidates, hit in results:
        mark = "PASS" if hit else "FAIL"
        print(f"[{mark}] {case['file']}: expected={case['expected']} got={candidates}")

    accuracy = correct / len(cases)
    print(f"\naccuracy: {correct}/{len(cases)} = {accuracy:.3f} (threshold {args.threshold})")
    if accuracy < args.threshold:
        print("FAIL: selector accuracy below threshold")
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
