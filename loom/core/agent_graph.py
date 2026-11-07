"""LangGraph agent graph with HITL nodes (tech-spec §3, §4).

Ported from Biomni's agent/a1.py generate node (lines 1381-1469) and
workflow wiring (lines 1606-1643), extended with explicit HITL approve_*
nodes and a reject flow (§4 — new functionality, not present in Biomni).

Graph topology (§4):

    START → select_pipeline → [approve_pipeline_choice?] → plan
          → [approve_plan?] → prepare_params → [approve_params?]
          → run_pipeline → generate ⇄ execute (glue-code loop)
          → interpret → [approve_conclusion?] → END

The generate/execute cycle is the ordinary Biomni loop embedded between
``run_pipeline`` and ``interpret``: after the pipeline stage, the agent may
run glue code (``<execute>``) before interpreting results. When ``generate``
produces a ``<solution>``, the flow proceeds to ``interpret``.

HITL semantics (§4):
- ``interrupt_before`` on an approve_* node = the graph stops BEFORE that
  node; state is checkpointed; ``hitl_pending`` in the state says what is
  awaited.
- Approve: resume the graph (``graph.stream(None, config)``) — it continues
  from the approve node.
- Reject: write ``reject_comment`` into the state (``graph.update_state``),
  then resume — the approve node turns the comment into a HumanMessage and
  the conditional edge routes back to the previous stage (select/plan/
  params/interpret), which re-runs with the comment in the message history.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any, TypedDict, cast

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langgraph.graph import END, START, StateGraph

from loom.core.context import build_llm_messages
from loom.core.execution import ExecutionResult
from loom.core.self_critic import make_self_critic_node

logger = logging.getLogger(__name__)

# Retries of malformed LLM output before the conversation is terminated
MAX_PARSING_ERROR_RETRIES = 2


class _AgentStateCore(TypedDict):
    """Required core of the agent state (tech-spec §3)."""

    messages: list[BaseMessage]
    next_step: str | None
    hitl_pending: dict | None  # what awaits approval (§4)
    critic_count: int  # self-critic rounds already produced
    reject_comment: str | None  # HITL reject comment (§4 reject flow)


class AgentState(_AgentStateCore, total=False):
    """State of the Loom agent graph (tech-spec §3).

    The optional extension fields (WP2) carry the pipeline-run context between
    stage nodes; they are checkpointed, which is what makes graceful shutdown
    of a running Nextflow process possible (§13.1): ``run_id``/``work_dir``
    are fixed in the checkpoint by ``prepare_run`` BEFORE ``run_pipeline``
    blocks on the Nextflow process.
    """

    pipeline: str | None  # explicit pipeline name (analysis.yaml; selector — WP1)
    plan: str | None  # execution plan text (approve_plan content)
    params: dict | None  # validated pipeline parameters (approve_params content)
    run_id: str | None  # Nextflow run id, fixed before the run starts
    work_dir: str | None  # Nextflow work dir, fixed before the run starts
    run_result: dict | None  # {run_id, work_dir, exit_code, resumed}
    report: str | None  # session report summary (approve_conclusion content)
    interventions: list[dict] | None  # WP4 self-healing log (§2.6 product-plan)
    outputs: dict | None  # produced results for the WP5 verdict (§12)
    error_count: int  # consecutive LLM-call failures in generate (audit №5)
    last_error: str | None  # last LLM-call error message for UI/report (audit №6)
    qc_preflight: dict | None  # optional QC gate result before the main run
    qc_approved: bool  # human forced the main run past a non-passing QC gate
    active_plan: dict | None  # {"plan_id", "revision"} fixed before the run
    qc_plan: dict | None  # the preflight plan revision fixed before the gate
    execute_count: int  # generate/execute steps taken (bounded by max_steps)


@dataclass
class HitlConfig:
    """Which approval steps are enabled (tech-spec §4).

    Each flag adds ``interrupt_before`` on the corresponding approve_* node.
    """

    approve_pipeline_choice: bool = False
    approve_plan: bool = False
    approve_params: bool = False
    approve_conclusion: bool = False


# --- generate node (ported from a1.py:1381-1469) ---------------------------


def make_generate_node(
    llm: Any,
    system_prompt: str,
    recent_turns: int = 3,
    max_observation_chars: int = 800,
    max_steps: int | None = 40,
) -> Callable[[AgentState], AgentState]:
    """Create the generate node bound to an LLM and a system prompt.

    The prompt sent to the LLM is provably bounded (plan §1.1): the message
    history is pruned deterministically via
    [build_llm_messages](loom/core/context.py) — the last ``recent_turns``
    messages stay verbatim, older messages collapse to bounded digests.

    Parses ``<execute>``/``<solution>``/``</think>`` tags from the LLM
    response, appends the AIMessage to the state and sets ``next_step``.
    Malformed output (no tags) triggers a correction round-trip; after
    ``MAX_PARSING_ERROR_RETRIES`` repeated failures the conversation ends.

    Args:
        llm: Chat model with an ``invoke(messages)`` method.
        system_prompt: System prompt prepended to the pruned history.
        recent_turns: Trailing messages kept verbatim (plan §1.1).
        max_observation_chars: Bound for digests of older messages.
        max_steps: Hard cap on executed steps; None disables the cap.

    Returns:
        Node function ``state -> state`` compatible with LangGraph.

    """

    def generate(state: AgentState) -> AgentState:
        if max_steps is not None and state.get("execute_count", 0) >= max_steps:
            # A model that keeps emitting <execute> (for example retrying an
            # unfixable failure) must not burn provider calls until LangGraph's
            # recursion limit. End with the same explicit terminal message the
            # parsing limits use.
            state["next_step"] = "end"
            state["messages"].append(
                AIMessage(
                    content=(
                        f"Execution step budget exhausted ({max_steps} steps). "
                        "Review the run and start a new session with a narrower task."
                    )
                )
            )
            return state
        messages = build_llm_messages(
            system_prompt,
            state["messages"],
            recent_turns=recent_turns,
            max_observation_chars=max_observation_chars,
        )
        try:
            response = llm.invoke(messages)
        except Exception as e:  # LLM failures are handled in-loop, not re-raised
            # Audit №5/№6: count consecutive LLM-call failures, expose the
            # cause in the state (UI/report) and terminate after the limit.
            state["error_count"] = state.get("error_count", 0) + 1
            state["last_error"] = f"{type(e).__name__}: {e}"
            logger.exception("generate: LLM call failed (attempt %s)", state["error_count"])
            if state["error_count"] > MAX_PARSING_ERROR_RETRIES:
                state["next_step"] = "end"
                state["messages"].append(
                    AIMessage(
                        content=(
                            "Execution terminated due to repeated errors. "
                            "Please check your input and try again."
                        )
                    )
                )
            else:
                state["next_step"] = "generate"
            return state
        # A successful call ends any streak of consecutive failures (audit №5):
        # the fail-limit must only trigger on real consecutive errors.
        state["error_count"] = 0

        # Normalize Responses API content blocks (list of dicts) into a string
        content = response.content
        if isinstance(content, list):
            text_parts: list[str] = []
            for block in content:
                if isinstance(block, dict):
                    btype = block.get("type")
                    if btype in ("text", "output_text", "redacted_text"):
                        part = block.get("text") or block.get("content") or ""
                        if isinstance(part, str):
                            text_parts.append(part)
            msg = "".join(text_parts)
        else:
            msg = str(content)

        # Fix incomplete tags
        if "<execute>" in msg and "</execute>" not in msg:
            msg += "</execute>"
        if "<solution>" in msg and "</solution>" not in msg:
            msg += "</solution>"
        if "<think>" in msg and "</think>" not in msg:
            # Unclosed think block (LLM response cut off): the raw tag would
            # otherwise leak into the message history and confuse the next
            # generate call — truncate everything from the opening tag to the
            # end (audit №4).
            logger.warning("generate: unclosed <think> tag in LLM output — truncated")
            msg = msg[: msg.index("<think>")]

        think_match = re.search(r"<think>(.*?)</think>", msg, re.DOTALL | re.IGNORECASE)
        execute_match = re.search(r"<execute>(.*?)</execute>", msg, re.DOTALL | re.IGNORECASE)
        answer_match = re.search(r"<solution>(.*?)</solution>", msg, re.DOTALL | re.IGNORECASE)

        # Fallback: a bare code block without a solution is treated as execute
        if not execute_match:
            code_block_match = re.search(r"```(?:python|bash|r)?\s*(.*?)```", msg, re.DOTALL)
            if code_block_match and not answer_match:
                execute_match = code_block_match

        state["messages"].append(AIMessage(content=msg.strip()))

        if answer_match:
            state["next_step"] = "end"
        elif execute_match:
            state["next_step"] = "execute"
        elif think_match:
            # A response truncated between the think tags has no execute/solution
            # block: without a counter it loops generate -> generate forever.
            state["error_count"] = state.get("error_count", 0) + 1
            if state["error_count"] >= MAX_PARSING_ERROR_RETRIES:
                state["next_step"] = "end"
            else:
                state["next_step"] = "generate"
        else:
            # Count previous correction attempts (HumanMessages appended by
            # this node). a1.py counted AIMessages, but neither model outputs
            # nor the correction text match the capitalised marker — counting
            # our own corrections (case-insensitive) terminates reliably after
            # MAX_PARSING_ERROR_RETRIES.
            error_count = 0
            for message in state["messages"]:
                if not isinstance(message, HumanMessage):
                    continue
                # ``content`` is ``str | list[str | dict]``: normalize before matching.
                text = message.content if isinstance(message.content, str) else str(message.content)
                if "there are no tags" in text.lower():
                    error_count += 1

            if error_count >= MAX_PARSING_ERROR_RETRIES:
                state["next_step"] = "end"
                state["messages"].append(
                    AIMessage(
                        content=(
                            "Execution terminated due to repeated parsing errors. "
                            "Please check your input and try again."
                        )
                    )
                )
            else:
                state["messages"].append(
                    HumanMessage(
                        content=(
                            "Each response must include thinking process followed by "
                            "either <execute> or <solution> tag. But there are no tags "
                            "in the current response. Please follow the instruction, "
                            "fix and regenerate the response again."
                        )
                    )
                )
                state["next_step"] = "generate"

        return state

    return generate


# --- execute node (ported from a1.py:1471-1553) -----------------------------


def make_execute_node(
    execute_fn: Callable[[str, int], ExecutionResult], timeout_s: int = 600
) -> Callable[[AgentState], AgentState]:
    """Create the execute node bound to an execution function.

    Extracts the code from the last ``<execute>`` block, runs it through
    ``execute_fn(code, timeout_s)`` (see [loom/core/execution.py](loom/core/execution.py))
    and appends the observation as an AIMessage.

    Args:
        execute_fn: Callable ``(code: str, timeout_s: int) -> ExecutionResult``.
        timeout_s: Default execution timeout in seconds.

    Returns:
        Node function ``state -> state`` compatible with LangGraph.

    """

    def execute(state: AgentState) -> AgentState:
        state["execute_count"] = state.get("execute_count", 0) + 1
        last_message = str(state["messages"][-1].content)
        if "<execute>" in last_message and "</execute>" not in last_message:
            last_message += "</execute>"

        execute_match = re.search(r"<execute>(.*?)</execute>", last_message, re.DOTALL)
        if execute_match:
            code = execute_match.group(1)
            exec_result = execute_fn(code, timeout_s)

            observation = exec_result.output
            if exec_result.error:
                observation = f"{observation}\n[exit_code={exec_result.exit_code}]"

            state["messages"].append(
                AIMessage(content=f"\n<observation>{observation}</observation>".strip())
            )

        return state

    return execute


# --- HITL stage and approve nodes (§4) --------------------------------------


def _make_stage_node(
    stage_fn: Callable[[AgentState], Any], hitl_type: str, hitl_enabled: bool
) -> Callable[[AgentState], Any]:
    """Wrap a pipeline stage node so it marks pending approval (§4)."""

    def stage_node(state: AgentState) -> AgentState:
        result = stage_fn(state)
        if isinstance(result, dict):
            state = cast(AgentState, result)
        if hitl_enabled:
            state["hitl_pending"] = {"type": hitl_type}
        return state

    return stage_node


def _make_approve_node(
    approve_type: str, back_node: str, forward_target: str
) -> tuple[Callable[[AgentState], AgentState], Callable[[AgentState], str]]:
    """Create an approve_* passthrough node and its router (§4).

    On resume without rejection the node clears ``hitl_pending`` and the
    router forwards to ``forward_target``. On reject (``reject_comment`` set
    in the state before resume) the comment is appended as a HumanMessage,
    the comment is cleared, and the router sends the flow back to
    ``back_node`` — the previous stage re-runs with the comment in history.
    """

    def approve_node(state: AgentState) -> AgentState:
        comment = state.get("reject_comment")
        if comment:
            state["messages"].append(
                HumanMessage(content=f"Rejected {approve_type}. Feedback: {comment}")
            )
            state["reject_comment"] = None
            state["hitl_pending"] = None
            state["next_step"] = back_node
        else:
            state["hitl_pending"] = None
            state["next_step"] = None
        return state

    def approve_router(state: AgentState) -> str:
        if state.get("next_step") == back_node:
            return back_node
        return forward_target

    return approve_node, approve_router


# --- default stage stubs (real implementations arrive in T0.7+/T0.9) --------


def _manual_review_node(state: AgentState) -> AgentState:
    """Passthrough after a human reviewed a failed run (WP4, §13.1).

    The graph pauses BEFORE this node (``interrupt_before``) when the run
    node sets ``hitl_pending = {"type": "manual_review", ...}`` — self-healing
    exhausted and the agent retry failed. On approve the node clears the
    pending marker and the flow continues into the generate/execute loop.
    """
    state["hitl_pending"] = None
    return state


# --- graph assembly ---------------------------------------------------------


def build_graph(
    llm: Any,
    system_prompt: str,
    execute_fn: Callable[[str, int], ExecutionResult],
    run_pipeline_fn: Callable[[AgentState], AgentState],
    select_pipeline_fn: Callable[[AgentState], AgentState],
    plan_fn: Callable[[AgentState], AgentState],
    prepare_params_fn: Callable[[AgentState], AgentState],
    interpret_fn: Callable[[AgentState], Any],
    checkpointer: Any = None,
    hitl_config: HitlConfig | None = None,
    self_critic: bool = False,
    self_critic_rounds: int = 1,
    timeout_s: int = 600,
    prepare_run_fn: Callable[[AgentState], AgentState] | None = None,
    qc_preflight_fn: Callable[[AgentState], AgentState] | None = None,
    preflight_qc: bool = False,
    selector_mode: bool = False,
    context_recent_turns: int = 3,
    context_max_observation_chars: int = 800,
    max_steps: int | None = 40,
) -> Any:
    """Build the Loom agent graph (tech-spec §3, §4).

    Args:
        llm: Chat model with an ``invoke(messages)`` method.
        system_prompt: System prompt for the generate node.
        execute_fn: Code executor ``(code, timeout_s) -> ExecutionResult``
            (see [loom/core/execution.py](loom/core/execution.py)).
        run_pipeline_fn: Pipeline runner node (T0.9) — required (T14: the
            dead ``_stub_*`` defaults were removed).
        select_pipeline_fn: Selector node (T0.7) — required.
        plan_fn: Planning node — required.
        prepare_params_fn: Params preparation node — required.
        interpret_fn: Interpretation node — required.
        checkpointer: LangGraph checkpointer (SqliteSaver in MVP,
            MemorySaver in tests).
        hitl_config: Which approve_* interrupts are enabled; None → all off.
        self_critic: Whether to insert the self-critic node after generate.
        self_critic_rounds: Max critique rounds when ``self_critic`` is on.
        timeout_s: Default code execution timeout.
        prepare_run_fn: Run-preparation node (WP2 graceful shutdown): fixes
            run_id/work_dir in the state BEFORE run_pipeline blocks on the
            Nextflow process, so a server restart resumes instead of launching
            a second run (§13.1). None → no node (direct edge).
        qc_preflight_fn: Optional QC gate node between prepare_run and the
            main run. It sets hitl_pending type qc_gate when data quality does
            not pass; the human can still force the run.
        preflight_qc: Enable the qc_gate interrupt (LOOM_PREFLIGHT_QC).
        context_recent_turns: Bounded context (plan §1.1): trailing messages
            kept verbatim in the generate prompt
            (``LoomConfig.context_recent_turns``).
        context_max_observation_chars: Bound for digests of older messages
            (``LoomConfig.context_max_observation_chars``).
        max_steps: Hard cap on generate/execute steps (agent_max_steps); None
            disables the cap.
        selector_mode: WP1 selector path (analysis.yaml without an explicit
            pipeline): the select node sets ``hitl_pending`` itself on low
            confidence and the flow then passes through
            ``approve_pipeline_choice`` (which always interrupts in this
            mode); a confident choice continues directly to ``plan``.

    Returns:
        Compiled LangGraph (with checkpointer and HITL interrupts).

    """
    hitl_config = hitl_config or HitlConfig()

    # `Any`: langgraph 1.x types `add_node` through a Protocol parameterised by
    # contravariant TypedDict TypeVars, which mypy cannot match against
    # `Callable[[AgentState], ...]` values (node factories return callables).
    # The graph wiring itself is exercised by tests/test_graph.py.
    workflow: Any = StateGraph(AgentState)

    # Pipeline stages (wrapped to set hitl_pending when the flag is on)
    workflow.add_node(
        "select_pipeline",
        _make_stage_node(
            select_pipeline_fn,
            "pipeline_choice",
            hitl_config.approve_pipeline_choice,
        ),
    )
    workflow.add_node(
        "plan",
        _make_stage_node(plan_fn, "plan", hitl_config.approve_plan),
    )
    workflow.add_node(
        "prepare_params",
        _make_stage_node(
            prepare_params_fn,
            "params",
            hitl_config.approve_params,
        ),
    )
    workflow.add_node("run_pipeline", run_pipeline_fn)
    workflow.add_node(
        "interpret",
        _make_stage_node(interpret_fn, "conclusion", hitl_config.approve_conclusion),
    )

    # Approve passthrough nodes + reject-aware routers
    approve_pc, route_pc = _make_approve_node("pipeline_choice", "select_pipeline", "plan")
    approve_plan, route_plan = _make_approve_node("plan", "plan", "prepare_params")
    # When prepare_run exists, approve_params routes to it (it then chains to run_pipeline).
    after_params = "prepare_run" if prepare_run_fn is not None else "run_pipeline"
    approve_params, route_params = _make_approve_node("params", "prepare_params", after_params)
    approve_conclusion, route_conclusion = _make_approve_node("conclusion", "interpret", END)
    approve_qc, route_qc = _make_approve_node("qc_gate", "qc_preflight", "run_pipeline")

    workflow.add_node("approve_pipeline_choice", approve_pc)
    workflow.add_node("approve_plan", approve_plan)
    workflow.add_node("approve_params", approve_params)
    workflow.add_node("approve_conclusion", approve_conclusion)
    workflow.add_node("approve_qc", approve_qc)

    # Ordinary generate/execute glue loop
    workflow.add_node(
        "generate",
        make_generate_node(
            llm,
            system_prompt,
            recent_turns=context_recent_turns,
            max_observation_chars=context_max_observation_chars,
            max_steps=max_steps,
        ),
    )
    workflow.add_node("execute", make_execute_node(execute_fn, timeout_s))

    if self_critic:
        workflow.add_node(
            "self_critic",
            make_self_critic_node(
                llm,
                self_critic_rounds,
                system_prompt=system_prompt,
                recent_turns=context_recent_turns,
                max_observation_chars=context_max_observation_chars,
            ),
        )
        workflow.add_conditional_edges(
            "generate",
            lambda state: state.get("next_step"),
            path_map={
                "execute": "execute",
                "generate": "generate",
                "end": "self_critic",
            },
        )
        workflow.add_conditional_edges(
            "self_critic",
            lambda state: state.get("next_step"),
            path_map={"generate": "generate", "end": "interpret"},
        )
    else:
        workflow.add_conditional_edges(
            "generate",
            lambda state: state.get("next_step"),
            path_map={"execute": "execute", "generate": "generate", "end": "interpret"},
        )

    # Main chain (§4)
    workflow.add_edge(START, "select_pipeline")
    if selector_mode:
        # WP1 selector: the select node sets hitl_pending itself when it
        # falls back; only then does the flow pass through the approve gate.
        def _select_route(state: AgentState) -> str:
            pending = state.get("hitl_pending")
            if pending and pending.get("type") == "pipeline_choice":
                return "approve_pipeline_choice"
            if not state.get("pipeline"):
                # No pipeline fits the task: agent-only answer path
                # (``LoomConfig.agent_fallback_enabled``). Skip plan/params/
                # run_pipeline and let the generate/execute loop answer the
                # task directly; ``interpret`` then renders the report.
                return "generate"
            return "plan"

        workflow.add_conditional_edges(
            "select_pipeline",
            _select_route,
            path_map={
                "approve_pipeline_choice": "approve_pipeline_choice",
                "plan": "plan",
                "generate": "generate",
            },
        )
    else:
        workflow.add_edge("select_pipeline", "approve_pipeline_choice")
    workflow.add_conditional_edges(
        "approve_pipeline_choice",
        route_pc,
        path_map={"plan": "plan", "select_pipeline": "select_pipeline"},
    )
    workflow.add_edge("plan", "approve_plan")
    workflow.add_conditional_edges(
        "approve_plan", route_plan, path_map={"prepare_params": "prepare_params", "plan": "plan"}
    )
    workflow.add_edge("prepare_params", "approve_params")
    if prepare_run_fn is not None:
        workflow.add_node("prepare_run", prepare_run_fn)
        workflow.add_conditional_edges(
            "approve_params",
            route_params,
            path_map={"prepare_run": "prepare_run", "prepare_params": "prepare_params"},
        )
        if qc_preflight_fn is not None:
            workflow.add_node("qc_preflight", qc_preflight_fn)

            def _qc_route(state: AgentState) -> str:
                pending = state.get("hitl_pending")
                if pending and pending.get("type") == "qc_gate":
                    return "approve_qc"
                return "run_pipeline"

            workflow.add_edge("prepare_run", "qc_preflight")
            workflow.add_conditional_edges(
                "qc_preflight",
                _qc_route,
                path_map={"approve_qc": "approve_qc", "run_pipeline": "run_pipeline"},
            )
            workflow.add_conditional_edges(
                "approve_qc",
                route_qc,
                path_map={"run_pipeline": "run_pipeline", "qc_preflight": "qc_preflight"},
            )
        else:
            workflow.add_edge("prepare_run", "run_pipeline")
    else:
        workflow.add_conditional_edges(
            "approve_params",
            route_params,
            path_map={"run_pipeline": "run_pipeline", "prepare_params": "prepare_params"},
        )

    # WP4 (§13.1): a run that exhausted self-healing and the agent retry sets
    # hitl_pending type=manual_review — the graph pauses before the
    # manual_review node instead of entering the agent loop.
    def _run_route(state: AgentState) -> str:
        pending = state.get("hitl_pending")
        if pending and pending.get("type") == "manual_review":
            return "manual_review"
        run_result = state.get("run_result") or {}
        if run_result.get("exit_code") == 0:
            # A verified pipeline run needs no further shell work: interpret
            # renders the report from machine facts. Sending a successful
            # reproduce run through the free generate/execute loop let the
            # model retry commands and never reach the report.
            return "interpret"
        return "generate"

    workflow.add_node("manual_review", _manual_review_node)
    workflow.add_conditional_edges(
        "run_pipeline",
        _run_route,
        path_map={
            "manual_review": "manual_review",
            "generate": "generate",
            "interpret": "interpret",
        },
    )
    workflow.add_edge("manual_review", "generate")
    workflow.add_edge("execute", "generate")
    workflow.add_edge("interpret", "approve_conclusion")
    workflow.add_conditional_edges(
        "approve_conclusion",
        route_conclusion,
        path_map={END: END, "interpret": "interpret"},
    )

    interrupt_before = [
        node
        for node, enabled in (
            ("approve_pipeline_choice", hitl_config.approve_pipeline_choice or selector_mode),
            ("approve_plan", hitl_config.approve_plan),
            ("approve_params", hitl_config.approve_params),
            ("approve_conclusion", hitl_config.approve_conclusion),
        )
        if enabled
    ]
    if preflight_qc and qc_preflight_fn is not None:
        interrupt_before.append("approve_qc")
    # WP4: manual review of an unhealable failed run always pauses (§13.1).
    interrupt_before.append("manual_review")

    return workflow.compile(checkpointer=checkpointer, interrupt_before=interrupt_before)


# --- session-level API (§4: thread_id = session_id, never hardcoded) --------


def _config(session_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": session_id}}


def run(graph: Any, session_id: str, prompt: str) -> Iterator[dict[str, Any]]:
    """Stream graph step updates for a new prompt.

    Args:
        graph: Compiled graph from [build_graph](loom/core/agent_graph.py).
        session_id: Session identifier used as the checkpointer thread_id.
        prompt: User prompt.

    Yields:
        ``{node_name: state_update}`` dicts (``stream_mode="updates"``).

    """
    inputs: AgentState = {
        "messages": [HumanMessage(content=prompt)],
        "next_step": None,
        "hitl_pending": None,
        "critic_count": 0,
        "reject_comment": None,
    }
    yield from graph.stream(inputs, _config(session_id), stream_mode="updates")


def get_pending(graph: Any, session_id: str) -> dict[str, Any] | None:
    """Return what awaits approval, or None if the graph is not paused."""
    snapshot = graph.get_state(_config(session_id))
    if not snapshot.next:
        return None
    pending = snapshot.values.get("hitl_pending")
    return pending if pending else {"waiting_before": list(snapshot.next)}


def approve(graph: Any, session_id: str) -> Iterator[dict[str, Any]]:
    """Resume a paused graph (approve semantics, §4)."""
    yield from graph.stream(None, _config(session_id), stream_mode="updates")


def reject(graph: Any, session_id: str, comment: str) -> Iterator[dict[str, Any]]:
    """Reject the pending step: comment → HumanMessage → back to previous stage.

    Writes ``reject_comment`` into the checkpointed state, then resumes; the
    approve node turns the comment into a HumanMessage and the conditional
    edge routes back to the previous stage (§4 reject flow).
    """
    config = _config(session_id)
    graph.update_state(config, {"reject_comment": comment})
    yield from graph.stream(None, config, stream_mode="updates")
