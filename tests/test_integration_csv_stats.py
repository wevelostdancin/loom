"""Integration test: "compute CSV statistics" end-to-end without Biomed (T0.6).

Proves the loom core (tech-spec §2.3 step 8) works as a whole, with no Biomed
layer and no real LLM API:

- a scripted decider emits one ``run_python`` call with pure-stdlib Python
  (csv + statistics) that reads a CSV and prints mean/std, then a final answer;
- the real sandboxed Python tool from [loom/agent/tools/code.py](loom/agent/tools/code.py)
  runs the code in the persistent REPL;
- the agent loop drives the session through the service (the one runtime);
- the durable transcript contains the tool observation with the printed
  statistics and the final answer whose numbers match the expected mean/std
  (computed in the test with the same stdlib functions);
- importing the loom core in a clean subprocess never loads any ``biomni.*``
  module.
"""

import csv
import statistics
import subprocess
import sys
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from loom.agent.loop import ModelDecision
from loom.agent.transcript import TOOL, TranscriptStore
from loom.core.config import LoomConfig
from loom.server.runner_service import SessionRunnerService
from loom.store import SessionStore
from tests.conftest import FakeLLM

REPO_ROOT = Path(__file__).resolve().parents[1]
SESSION_ID = "test-csv-1"

CSV_ROWS = [
    {"sample": "s1", "value": "2.0"},
    {"sample": "s2", "value": "4.0"},
    {"sample": "s3", "value": "4.0"},
    {"sample": "s4", "value": "4.0"},
    {"sample": "s5", "value": "6.0"},
]


def _make_csv(tmp_path: Path) -> Path:
    """Create a temporary CSV with a numeric ``value`` column."""
    csv_path = tmp_path / "measurements.csv"
    with open(csv_path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["sample", "value"])
        writer.writeheader()
        writer.writerows(CSV_ROWS)
    return csv_path


def _expected_stats() -> tuple[float, float]:
    """Expected mean/std, computed with the same stdlib functions."""
    values = [float(row["value"]) for row in CSV_ROWS]
    return statistics.mean(values), statistics.stdev(values)


@pytest.mark.slow
def test_csv_stats_end_to_end(tmp_path, monkeypatch):
    """Full loop: task → run_python (real sandbox) → final answer, no Biomed."""
    csv_path = _make_csv(tmp_path)
    expected_mean, expected_std = _expected_stats()
    execute_code = (
        "import csv, statistics\n"
        f'with open("{csv_path}") as f:\n'
        "    rows = list(csv.DictReader(f))\n"
        'values = [float(r["value"]) for r in rows]\n'
        "mean = statistics.mean(values)\n"
        "std = statistics.stdev(values)\n"
        'print(f"MEAN={mean:.6f}")\n'
        'print(f"STD={std:.6f}")\n'
    )
    solution_text = (
        "Descriptive statistics of the 'value' column: "
        f"mean={expected_mean:.6f}, std={expected_std:.6f}."
    )
    config = LoomConfig(
        db_path=str(tmp_path / "loom.db"),
        artifact_root=str(tmp_path / "runs"),
        data_roots=[str(tmp_path)],
        agent_max_steps=5,
    )
    store = SessionStore(config.db_path)
    store.create_session(
        SESSION_ID,
        source="test",
        task_text="Посчитай описательную статистику по CSV",
        data_dir=str(tmp_path),
        mode="explore",
    )
    service = SessionRunnerService(
        store,
        config,
        llm=FakeLLM([AIMessage(content="unused: the decider is scripted")]),
    )
    decisions = iter(
        [
            ModelDecision(
                thought="посчитаю статистику",
                tool="run_python",
                arguments={"code": execute_code},
                tool_call_id="call-1",
            ),
            ModelDecision(thought="готово", final=solution_text),
        ]
    )
    monkeypatch.setattr(
        service,
        "_build_decider",
        lambda session_id, task, registry: lambda observations: next(decisions),
    )
    try:
        service._execute_inner(SESSION_ID, "start")
        assert store.get_session(SESSION_ID)["status"] == "done"
        entries = TranscriptStore(store).load(SESSION_ID)
        events = service.events.replay(SESSION_ID)
    finally:
        service.shutdown()
        store.close()

    # The run_python step really ran: the observation carries the printed stats.
    observation = next(
        entry for entry in entries if entry.role == TOOL and "MEAN=" in entry.content
    )
    assert f"MEAN={expected_mean:.6f}" in observation.content
    assert f"STD={expected_std:.6f}" in observation.content

    # The terminal event carries the final answer with the expected numbers.
    done = next(event for event in events if event.kind == "done")
    assert f"{expected_mean:.6f}" in done.payload["final"]
    assert f"{expected_std:.6f}" in done.payload["final"]


def test_loom_imports_do_not_pull_biomni():
    """Importing the loom core in a clean interpreter loads no biomni.* modules."""
    probe = (
        "import sys\n"
        "import loom.agent.loop, loom.core.execution\n"
        "assert 'loom.agent.loop' in sys.modules\n"
        "biomni_loaded = [m for m in sys.modules if m.startswith('biomni')]\n"
        "assert not biomni_loaded, f'biomni modules loaded: {biomni_loaded}'\n"
        "print('ok')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO_ROOT,
        timeout=120,
    )
    assert result.returncode == 0, f"stderr:\n{result.stderr}"
    assert "ok" in result.stdout
