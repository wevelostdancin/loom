"""Tests for loom.core.agent_graph: build_graph, HITL interrupts, reject flow.

Phase 3 (plan §3.1/§3.2): LLM-driven plan/interpret stage nodes with STRICT
JSON output and deterministic fallbacks.
"""

import json

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import MemorySaver

from loom.app.session_graph import make_stage_nodes
from loom.core.agent_graph import (
    MAX_PARSING_ERROR_RETRIES,
    HitlConfig,
    build_graph,
    get_pending,
    make_generate_node,
    reject,
    run,
)
from loom.core.config import NextflowConfig
from loom.core.execution import ExecutionResult
from loom.provenance.report import render_interpretation_report
from loom.registry.loader import AnalysisSpec, PipelineSpec
from tests.conftest import FakeLLM

SYSTEM_PROMPT = "You are a test agent."

# Built by concatenation so the raw tags never appear verbatim in this file
THINK_OPEN = "<" + "think" + ">"
THINK_CLOSE = "</" + "think" + ">"


def _passthrough(state):
    """Stage no-op (T14: build_graph stage fns are required now)."""
    return state


def make_graph(llm, hitl_config=None, **kwargs):
    return build_graph(
        llm=llm,
        system_prompt=SYSTEM_PROMPT,
        execute_fn=fake_execute,
        run_pipeline_fn=_passthrough,
        select_pipeline_fn=_passthrough,
        plan_fn=_passthrough,
        prepare_params_fn=_passthrough,
        interpret_fn=_passthrough,
        checkpointer=MemorySaver(),
        hitl_config=hitl_config,
        **kwargs,
    )


def fake_execute(code: str, timeout_s: int = 600) -> ExecutionResult:
    return ExecutionResult(output=f"fake-output for: {code.strip()[:40]}", exit_code=0)


def collect(iterator) -> list[dict]:
    return list(iterator)


class TestBasicLoop:
    def test_generate_execute_end_cycle(self, make_fake_llm):
        llm = make_fake_llm(
            [
                AIMessage(content="Thinking...\n<execute>\nprint('hi')\n</execute>"),
                AIMessage(content="Done.\n<solution>The answer is 42.</solution>"),
            ]
        )
        graph = make_graph(llm)

        updates = collect(run(graph, "sess-basic", "compute the answer"))

        executed_nodes = [next(iter(u)) for u in updates]
        assert "generate" in executed_nodes
        assert "execute" in executed_nodes
        assert "select_pipeline" in executed_nodes
        assert "interpret" in executed_nodes

        state = graph.get_state({"configurable": {"thread_id": "sess-basic"}})
        contents = [str(m.content) for m in state.values["messages"]]
        assert any("<observation>" in c and "fake-output" in c for c in contents)
        assert any("The answer is 42" in c for c in contents)

    def test_thread_id_is_session_id(self, make_fake_llm):
        llm = make_fake_llm([AIMessage(content="<solution>done</solution>")])
        graph = make_graph(llm)

        collect(run(graph, "my-session-xyz", "hello"))

        state = graph.get_state({"configurable": {"thread_id": "my-session-xyz"}})
        assert state.values["messages"][0].content == "hello"
        # A different thread_id must not see this session's state
        other = graph.get_state({"configurable": {"thread_id": "other-session"}})
        assert other.values is None or not other.values.get("messages")

    def test_a_verified_run_goes_straight_to_interpret(self, make_fake_llm):
        """A successful pipeline run must not enter the free generate loop."""
        llm = make_fake_llm([AIMessage(content="<solution>unused</solution>")])

        def run_ok(state):
            state["run_result"] = {"exit_code": 0, "work_dir": "/tmp/work"}
            return state

        graph = build_graph(
            llm=llm,
            system_prompt=SYSTEM_PROMPT,
            execute_fn=fake_execute,
            run_pipeline_fn=run_ok,
            select_pipeline_fn=_passthrough,
            plan_fn=_passthrough,
            prepare_params_fn=_passthrough,
            interpret_fn=_passthrough,
            checkpointer=MemorySaver(),
        )

        updates = collect(run(graph, "sess-success", "run the analysis"))
        executed_nodes = [next(iter(u)) for u in updates]

        assert "run_pipeline" in executed_nodes
        assert "interpret" in executed_nodes
        assert "generate" not in executed_nodes

    def test_generate_stops_at_the_step_budget(self):
        """The generate/execute loop is bounded even when the model never stops."""
        node = make_generate_node(
            FakeLLM([AIMessage(content="<solution>unused</solution>")]), "sys", max_steps=3
        )
        state = {"messages": [], "execute_count": 3}

        result = node(state)

        assert result["next_step"] == "end"
        assert "step budget exhausted" in str(result["messages"][-1].content)

    def test_parsing_retry_then_end(self, make_fake_llm):
        llm = make_fake_llm([AIMessage(content="no tags at all")] * 3)
        graph = make_graph(llm)

        collect(run(graph, "sess-retry", "do something"))

        state = graph.get_state({"configurable": {"thread_id": "sess-retry"}})
        contents = [str(m.content) for m in state.values["messages"]]
        assert any("repeated parsing errors" in c for c in contents)


class TestHitlInterrupt:
    def test_stops_before_plan_and_resumes(self, make_fake_llm):
        llm = make_fake_llm([AIMessage(content="<solution>plan ready</solution>")])
        graph = make_graph(llm, hitl_config=HitlConfig(approve_plan=True))

        updates = collect(run(graph, "sess-hitl", "run analysis"))
        executed_nodes = [next(iter(u)) for u in updates]
        # interrupt_before stops the graph BEFORE the approve_plan node
        # (plan itself has already run)
        assert "approve_plan" not in executed_nodes
        assert "__interrupt__" in executed_nodes

        snapshot = graph.get_state({"configurable": {"thread_id": "sess-hitl"}})
        assert snapshot.next == ("approve_plan",)
        assert snapshot.values["hitl_pending"] == {"type": "plan"}
        assert get_pending(graph, "sess-hitl") == {"type": "plan"}

        # Approve → resume → the flow continues from approve_plan to the end
        updates = collect(approve_iter(graph, "sess-hitl"))
        executed_nodes = [next(iter(u)) for u in updates]
        assert "approve_plan" in executed_nodes
        assert "prepare_params" in executed_nodes
        assert "interpret" in executed_nodes

        snapshot = graph.get_state({"configurable": {"thread_id": "sess-hitl"}})
        assert snapshot.next == ()

    def test_no_interrupt_when_hitl_off(self, make_fake_llm):
        llm = make_fake_llm([AIMessage(content="<solution>done</solution>")])
        graph = make_graph(llm, hitl_config=HitlConfig())

        updates = collect(run(graph, "sess-nohitl", "run analysis"))
        executed_nodes = [next(iter(u)) for u in updates]
        assert "plan" in executed_nodes
        assert "interpret" in executed_nodes


def approve_iter(graph, session_id):
    from loom.core.agent_graph import approve

    return approve(graph, session_id)


class TestRejectFlow:
    def test_reject_comment_in_messages_and_reroutes_back(self, make_fake_llm):
        llm = make_fake_llm([AIMessage(content="<solution>plan v1</solution>")])
        graph = make_graph(llm, hitl_config=HitlConfig(approve_plan=True))

        collect(run(graph, "sess-reject", "run analysis"))
        snapshot = graph.get_state({"configurable": {"thread_id": "sess-reject"}})
        assert snapshot.next == ("approve_plan",)

        messages_before = len(snapshot.values["messages"])

        # Reject: comment must land in messages and the flow must go back to plan
        updates = collect(reject(graph, "sess-reject", "Wrong contrast, use stress_vs_drought"))
        executed_nodes = [next(iter(u)) for u in updates]
        assert "approve_plan" in executed_nodes
        assert "plan" in executed_nodes  # routed back to the previous stage

        snapshot = graph.get_state({"configurable": {"thread_id": "sess-reject"}})
        contents = [str(m.content) for m in snapshot.values["messages"]]
        assert len(contents) > messages_before
        assert any("stress_vs_drought" in c for c in contents)
        assert any("Rejected plan" in c for c in contents)
        # reject_comment cleared after processing
        assert snapshot.values["reject_comment"] is None

    def test_reject_then_approve_completes(self, make_fake_llm):
        llm = make_fake_llm([AIMessage(content="<solution>plan v2</solution>")])
        graph = make_graph(llm, hitl_config=HitlConfig(approve_plan=True))

        collect(run(graph, "sess-rej2", "run analysis"))
        collect(reject(graph, "sess-rej2", "fix it"))
        # After reject the graph re-runs plan and pauses before approve_plan again
        snapshot = graph.get_state({"configurable": {"thread_id": "sess-rej2"}})
        assert snapshot.next == ("approve_plan",)

        collect(approve_iter(graph, "sess-rej2"))
        snapshot = graph.get_state({"configurable": {"thread_id": "sess-rej2"}})
        assert snapshot.next == ()


class TestSelfCriticWiring:
    def test_self_critic_loop_terminates(self, make_fake_llm):
        llm = make_fake_llm(
            [
                AIMessage(content="<solution>v1</solution>"),
                AIMessage(content="feedback: add more rigor"),
                AIMessage(content="<solution>v2 improved</solution>"),
            ]
        )
        graph = make_graph(llm, self_critic=True, self_critic_rounds=1)

        updates = collect(run(graph, "sess-critic", "solve it"))
        executed_nodes = [next(iter(u)) for u in updates]

        assert "self_critic" in executed_nodes
        assert executed_nodes.count("generate") >= 2

        snapshot = graph.get_state({"configurable": {"thread_id": "sess-critic"}})
        assert snapshot.values["critic_count"] == 1
        contents = [str(m.content) for m in snapshot.values["messages"]]
        assert any("feedbacks for improvement" in c for c in contents)


class TestGenerateNodeParsing:
    """Unit tests for the generate node tag handling (audit №4)."""

    @staticmethod
    def _state():
        return {
            "messages": [HumanMessage(content="do the task")],
            "next_step": None,
            "hitl_pending": None,
            "critic_count": 0,
            "reject_comment": None,
        }

    def test_multiline_think_block_is_recognised(self):
        # A think block spanning several lines must be matched (re.DOTALL)
        llm = FakeLLM(
            [
                AIMessage(
                    content=(
                        THINK_OPEN
                        + "\nline one\nline two\n"
                        + THINK_CLOSE
                        + "\n<solution>done</solution>"
                    )
                )
            ]
        )
        node = make_generate_node(llm, "sys")

        state = node(self._state())

        assert state["next_step"] == "end"

    def test_think_only_response_retries_generate(self):
        # A multiline think block without execute/solution routes back to
        # generate WITHOUT the parsing-error correction path
        llm = FakeLLM(
            [AIMessage(content=THINK_OPEN + "\nreasoning\nacross\nlines\n" + THINK_CLOSE)]
        )
        node = make_generate_node(llm, "sys")

        state = node(self._state())

        assert state["next_step"] == "generate"
        assert not any("there are no tags" in str(m.content) for m in state["messages"])

    def test_unclosed_think_is_truncated(self):
        # An unclosed think tag (LLM response cut off) must not leak the raw
        # tag into the message history: everything from the tag to the end is
        # truncated (audit №4)
        llm = FakeLLM([AIMessage(content="prefix text\n" + THINK_OPEN + " cut off mid-sentence")])
        node = make_generate_node(llm, "sys")

        state = node(self._state())

        ai_contents = [str(m.content) for m in state["messages"] if isinstance(m, AIMessage)]
        assert all(THINK_OPEN not in c for c in ai_contents)
        assert any("prefix text" in c for c in ai_contents)
        # Truncation leaves no tags → the correction path fires
        assert state["next_step"] == "generate"
        assert any("there are no tags" in str(m.content) for m in state["messages"])


class TestGenerateNodeErrorCount:
    """LLM-call failures: error_count/last_error in state (audit №5/№6)."""

    class _FailingLLM:
        """LLM stand-in that raises for the first ``fail_times`` calls."""

        def __init__(self, fail_times: int):
            self.calls = 0
            self.fail_times = fail_times

        def invoke(self, messages):
            self.calls += 1
            if self.calls <= self.fail_times:
                raise RuntimeError("boom")
            return AIMessage(content="<solution>ok</solution>")

    def _node(self, fail_times: int):
        return make_generate_node(self._FailingLLM(fail_times), "sys")

    @staticmethod
    def _state():
        return {
            "messages": [HumanMessage(content="do the task")],
            "next_step": None,
            "hitl_pending": None,
            "critic_count": 0,
            "reject_comment": None,
        }

    def test_error_increments_and_saves_last_error(self):
        node = self._node(fail_times=1)

        state = node(self._state())

        assert state["error_count"] == 1
        assert "RuntimeError: boom" in state["last_error"]
        assert state["next_step"] == "generate"  # retry, not terminate

    def test_success_resets_error_count(self):
        node = self._node(fail_times=1)
        state = node(self._state())
        assert state["error_count"] == 1

        state = node(state)  # second call succeeds

        assert state["error_count"] == 0
        assert state["next_step"] == "end"
        # last_error is kept for the UI/report
        assert "RuntimeError: boom" in state["last_error"]

    def test_consecutive_errors_terminate_after_limit(self):
        node = self._node(fail_times=99)
        state = self._state()

        for _ in range(MAX_PARSING_ERROR_RETRIES):
            state = node(state)
            assert state["next_step"] == "generate"

        state = node(state)
        assert state["next_step"] == "end"
        assert state["error_count"] == MAX_PARSING_ERROR_RETRIES + 1
        assert any("repeated errors" in str(m.content) for m in state["messages"])


class TestBoundedGeneratePrompt:
    """Plan §1.1: the generate loop sends a provably bounded prompt to the LLM."""

    OBS_OPEN = "<" + "observation" + ">"
    OBS_CLOSE = "</" + "observation" + ">"

    def _state_with_long_history(self):
        early = (
            f"{self.OBS_OPEN}stage=execute exit=0 first_line=EARLY-MARKER\n"
            + "x" * 10_000
            + f"{self.OBS_CLOSE}"
        )
        latest = f"{self.OBS_OPEN}small latest output{self.OBS_CLOSE}"
        # The early observation sits outside the recent window (3 turns):
        # [task, early, mid-1, mid-2, latest] → older = [task, early].
        return {
            "messages": (
                [
                    HumanMessage(content="do the task"),
                    AIMessage(content=early),
                    AIMessage(content="mid-1"),
                    AIMessage(content="mid-2"),
                    AIMessage(content=latest),
                ]
            ),
            "next_step": None,
            "hitl_pending": None,
            "critic_count": 0,
            "reject_comment": None,
        }

    def test_early_observation_pruned_latest_verbatim(self, make_fake_llm):
        """The early 10K observation is not sent verbatim; the latest one is."""
        llm = make_fake_llm([AIMessage(content="<solution>done</solution>")])
        node = make_generate_node(llm, SYSTEM_PROMPT)

        node(self._state_with_long_history())

        assert len(llm.calls) == 1
        sent = [str(m.content) for m in llm.calls[0]]
        assert not any("EARLY-MARKER" in c and "x" * 100 in c for c in sent), (
            "the early 10K observation must not reach the LLM verbatim"
        )
        assert any("small latest output" in c for c in sent), (
            "the newest observation must stay verbatim"
        )
        assert sent[0] == SYSTEM_PROMPT

    def test_prompt_size_bounded(self, make_fake_llm):
        """Total prompt size is bounded regardless of early message sizes."""
        llm = make_fake_llm([AIMessage(content="<solution>done</solution>")])
        node = make_generate_node(llm, SYSTEM_PROMPT, max_observation_chars=800)

        node(self._state_with_long_history())

        total = sum(len(str(m.content)) for m in llm.calls[0])
        # System prompt + 5 digested messages (<= ~800 chars each) + 1 verbatim
        # small observation — far below the ~50K raw history.
        assert total < 10_000


# --- Phase 3: LLM-driven plan/interpret stage nodes (plan §3.1/§3.2) ----------

_PLAN_JSON = json.dumps(
    {
        "steps": [
            {
                "name": "Validate inputs against the pipeline schema",
                "tool": "rnaseq-de-rice",
                "params": {"contrast": "stress_vs_control"},
            },
            {
                "name": "Launch the pipeline via the runner",
                "tool": "nf-core/rnaseq",
                "params": {},
            },
        ],
        "rationale": "standard RNA-seq differential expression workflow",
    }
)

_INTERPRETATION_JSON = json.dumps(
    {
        "verdict_hint": "reproduced",
        "key_findings": ["5 genes are differentially expressed under stress"],
        "caveats": ["single biological replicate"],
    }
)

_ANALYSIS_DICT = {
    "schema_version": 1,
    "pipeline": "rnaseq-de-rice",
    "session": "sess-stage-test",
    "inputs": {"fastq_dir": "/data/raw/"},
    "reference": {
        "organism": "Oryza_sativa",
        "assembly": "IRGSP-1.0",
        "source": "Ensembl Plants",
        "source_release": "release 59",
    },
    "parameters": {"contrast": "stress_vs_control"},
    "follow_up": None,
}

_PIPELINE_DICT = {
    "schema_version": 1,
    "name": "rnaseq-de-rice",
    "version": "1.0.0",
    "description": "test pipeline",
    "analysis_type": "rnaseq_de",
    "organism_scope": ["Oryza_sativa"],
    "input_types": ["fastq"],
    "reference_required": True,
    "nextflow": {"pipeline": "nf-core/rnaseq", "revision": "3.14.0"},
    "thresholds": {"overlap_de_genes": 0.8},
    "expected_outputs": [{"name": "de_table", "path": "results/de.tsv", "format": "tsv"}],
}


def _make_stage_nodes_for_test(stage_llm, tmp_path):
    """Real stage nodes with an optional stage LLM (plan §3.1/§3.2)."""
    return make_stage_nodes(
        AnalysisSpec.model_validate(_ANALYSIS_DICT),
        PipelineSpec.model_validate(_PIPELINE_DICT),
        None,
        NextflowConfig(work_dir=str(tmp_path)),
        session_id="sess-stage-test",
        stage_llm=stage_llm,
    )


def _plan_state():
    return {"messages": [HumanMessage(content="DE analysis of rice stress data")]}


def _interpret_state(tmp_path):
    return {
        "messages": [HumanMessage(content="DE analysis of rice stress data")],
        "pipeline": "rnaseq-de-rice",
        "run_result": {
            "run_id": "r1",
            "work_dir": str(tmp_path),
            "exit_code": 0,
            "resumed": False,
        },
    }


def _last_observation(state) -> dict:
    """Parse the trailing <observation> payload emitted by a stage node."""
    content = state["messages"][-1].content
    assert content.startswith("<observation>") and content.endswith("</observation>")
    return json.loads(content.removeprefix("<observation>").removesuffix("</observation>"))


class TestLlmPlanStage:
    def test_plan_node_emits_strict_json(self, tmp_path, make_fake_llm):
        """A JSON-emitting LLM produces a strict-JSON plan (plan §3.1)."""
        llm = make_fake_llm([AIMessage(content=_PLAN_JSON)])
        nodes = _make_stage_nodes_for_test(llm, tmp_path)

        state = nodes.plan_fn(_plan_state())

        plan = json.loads(state["plan"])
        assert plan["rationale"] == "standard RNA-seq differential expression workflow"
        assert [step["tool"] for step in plan["steps"]] == ["rnaseq-de-rice", "nf-core/rnaseq"]
        observation = _last_observation(state)
        assert observation["stage"] == "plan"
        assert observation["status"] == "ok"
        assert observation["summary"]["source"] == "llm"
        assert observation["summary"]["plan"] == plan
        # PLAN_TEMPLATE is exercised: the prompt asks for STRICT JSON.
        prompt = llm.calls[0][0].content
        assert "STRICT JSON" in prompt
        assert "DE analysis of rice stress data" in prompt

    def test_plan_node_falls_back_on_invalid_llm_json(self, tmp_path, make_fake_llm):
        """Invalid LLM output → the deterministic 3-step plan (plan §3.1)."""
        llm = make_fake_llm([AIMessage(content="1. [ ] Validate inputs\n2. [ ] Run")])
        nodes = _make_stage_nodes_for_test(llm, tmp_path)

        state = nodes.plan_fn(_plan_state())

        assert state["plan"].startswith("Plan for pipeline 'rnaseq-de-rice' 1.0.0")
        assert _last_observation(state)["summary"]["source"] == "fallback"

    def test_plan_node_falls_back_without_llm(self, tmp_path):
        """No stage LLM → the deterministic fallback plan directly."""
        nodes = _make_stage_nodes_for_test(None, tmp_path)

        state = nodes.plan_fn(_plan_state())

        assert state["plan"].startswith("Plan for pipeline 'rnaseq-de-rice' 1.0.0")
        assert _last_observation(state)["summary"]["source"] == "fallback"


class TestLlmInterpretStage:
    def test_interpret_node_json_in_markdown_out(self, tmp_path, make_fake_llm):
        """Strict-JSON LLM output; Markdown is rendered outside the LLM (§3.2)."""
        llm = make_fake_llm([AIMessage(content=_INTERPRETATION_JSON)])
        nodes = _make_stage_nodes_for_test(llm, tmp_path)

        state = nodes.interpret_fn(_interpret_state(tmp_path))

        # The LLM payload itself carries no Markdown — the report is produced
        # by the pure deterministic renderer from that JSON.
        assert "#" not in _INTERPRETATION_JSON
        parsed = json.loads(_INTERPRETATION_JSON)
        expected = render_interpretation_report(
            parsed, pipeline="rnaseq-de-rice", run_id="r1", exit_code=0, resumed=False
        )
        assert state["report"] == expected
        assert "# Session report" in state["report"]
        assert "- 5 genes are differentially expressed under stress" in state["report"]
        # The renderer is pure: same input → same output.
        assert (
            render_interpretation_report(
                parsed, pipeline="rnaseq-de-rice", run_id="r1", exit_code=0, resumed=False
            )
            == expected
        )
        assert _last_observation(state)["summary"]["report"] == state["report"]
        # INTERPRET_TEMPLATE is exercised: the prompt asks for STRICT JSON.
        prompt = llm.calls[0][0].content
        assert "STRICT JSON" in prompt
        assert "Results summary" in prompt

    def test_interpret_node_falls_back_on_markdown_llm_output(self, tmp_path, make_fake_llm):
        """A Markdown LLM reply is invalid JSON → deterministic fallback (§3.2)."""
        llm = make_fake_llm([AIMessage(content="## Findings\n**Genes:** A, B")])
        nodes = _make_stage_nodes_for_test(llm, tmp_path)

        state = nodes.interpret_fn(_interpret_state(tmp_path))

        assert "# Session report" in state["report"]
        assert "uncertain" in state["report"]
        assert "LLM interpretation unavailable" in state["report"]

    def test_interpret_node_falls_back_without_llm(self, tmp_path):
        """No stage LLM → the deterministic fallback interpretation (§3.2)."""
        nodes = _make_stage_nodes_for_test(None, tmp_path)

        state = nodes.interpret_fn(_interpret_state(tmp_path))

        assert "# Session report" in state["report"]
        assert "LLM interpretation unavailable" in state["report"]
