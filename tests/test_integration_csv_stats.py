"""Integration test: "compute CSV statistics" end-to-end without Biomed (T0.6).

Proves the loom core (tech-spec §2.3 step 8) works as a whole, with no
Biomed layer and no real LLM API:

- a scripted FakeLLM emits an ``<execute>`` block with pure-stdlib Python
  (csv + statistics) that reads a CSV and prints mean/std, then a
  ``<solution>``;
- the real ``execute`` from [loom/core/execution.py](loom/core/execution.py)
  runs the code in the persistent REPL;
- the graph runs through ``run()`` with a MemorySaver checkpointer and all
  HITL flags off;
- the final state contains the observation with the printed statistics and
  a ``<solution>`` whose numbers match the expected mean/std (computed in
  the test with the same stdlib functions);
- thread_id == session_id (verified via ``graph.get_state``);
- importing loom.core.agent_graph / loom.core.execution / loom.mcp.client in a
  clean subprocess never loads any ``biomni.*`` module.
"""

import csv
import statistics
import subprocess
import sys
from pathlib import Path

from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import MemorySaver

from loom.core.agent_graph import HitlConfig, build_graph, run
from loom.core.execution import ExecutionContext, execute
from loom.core.prompts.system import SYSTEM_PROMPT
from loom.core.sandbox import SandboxPolicy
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


def _passthrough(state):
    """Stage no-op (T14: build_graph stage fns are required now)."""
    return state


def _make_graph(llm: FakeLLM, execute_fn=execute):
    return build_graph(
        llm=llm,
        system_prompt=SYSTEM_PROMPT,
        execute_fn=execute_fn,  # real sandboxed code execution
        run_pipeline_fn=_passthrough,  # no pipeline in this scenario
        select_pipeline_fn=_passthrough,
        plan_fn=_passthrough,
        prepare_params_fn=_passthrough,
        interpret_fn=_passthrough,
        checkpointer=MemorySaver(),  # sqlite arrives in T0.11
        hitl_config=HitlConfig(),  # all approval flags off
    )


def test_csv_stats_end_to_end(tmp_path):
    """Full loop: prompt → execute (real REPL) → solution, no Biomed, no API."""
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
        f"Descriptive statistics of the 'value' column: "
        f"mean={expected_mean:.6f}, std={expected_std:.6f}."
    )
    llm = FakeLLM(
        [
            AIMessage(content=f"Thinking...\n<execute>\n{execute_code}\n</execute>"),
            AIMessage(content=f"Done.\n<solution>{solution_text}</solution>"),
        ]
    )
    # The CSV is outside the default sandbox workspace; explicitly allow the
    # test directory as a read-only root, mirroring a mounted data volume.
    context = ExecutionContext(
        SandboxPolicy(read_roots=(tmp_path,), workspace=tmp_path / "sandbox")
    )
    graph = _make_graph(
        llm, lambda code, timeout_s: execute(code, timeout_s=timeout_s, context=context)
    )

    updates = list(run(graph, SESSION_ID, "Посчитай описательную статистику по CSV"))

    # The generate → execute → generate → interpret chain really ran
    executed_nodes = [next(iter(u)) for u in updates]
    assert "generate" in executed_nodes
    assert "execute" in executed_nodes
    assert "interpret" in executed_nodes

    # Final state via the checkpointer, thread_id == session_id
    state = graph.get_state({"configurable": {"thread_id": SESSION_ID}})
    contents = [str(m.content) for m in state.values["messages"]]

    # The execute step really ran: observation contains the printed stats
    observation = next(c for c in contents if "<observation>" in c)
    assert f"MEAN={expected_mean:.6f}" in observation
    assert f"STD={expected_std:.6f}" in observation

    # The final state contains a <solution> with the expected numbers
    solution = next(c for c in contents if "<solution>" in c)
    assert f"{expected_mean:.6f}" in solution
    assert f"{expected_std:.6f}" in solution

    # The FakeLLM consumed exactly the two scripted responses
    assert len(llm.calls) == 2

    # Session isolation: another thread_id sees no state
    other = graph.get_state({"configurable": {"thread_id": "other-session"}})
    assert other.values is None or not other.values.get("messages")


def test_loom_imports_do_not_pull_biomni():
    """Importing the loom core in a clean interpreter loads no biomni.* modules."""
    probe = (
        "import sys\n"
        "import loom.core.agent_graph, loom.core.execution, loom.mcp.client\n"
        "assert 'loom.core.agent_graph' in sys.modules\n"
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
