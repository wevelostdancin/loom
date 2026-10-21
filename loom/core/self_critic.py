"""Self-critic node for the Loom agent (tech-spec §2.3 step 5).

Ported from Biomni's agent/a1.py ``execute_self_critic`` (lines 1579-1604).
The critic counter lives in the graph state (``AgentState.critic_count``)
instead of a class attribute, so the node is a pure function of state.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from langchain_core.messages import HumanMessage

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Any

    from langchain_core.messages import BaseMessage


def _extract_user_task(messages: list[BaseMessage]) -> str:
    """Extract the original user task (first HumanMessage) from the history."""
    for message in messages:
        if isinstance(message, HumanMessage):
            return str(message.content)
    return "(no user task found)"


def make_self_critic_node(
    llm: Any,
    max_critic_rounds: int = 1,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Create a self-critic node function bound to an LLM.

    The node reviews the conversation so far, appends harsh constructive
    feedback as a HumanMessage, and routes back to ``generate`` until
    ``max_critic_rounds`` critiques have been produced; then it routes to
    ``end`` (the caller's conditional edge decides the actual next node).

    Args:
        llm: Chat model with an ``invoke(messages)`` method.
        max_critic_rounds: Number of critique rounds before giving up.

    Returns:
        Node function ``state -> state`` compatible with LangGraph.

    """

    def self_critic_node(state: dict) -> dict:
        critic_count = state.get("critic_count") or 0
        if critic_count < max_critic_rounds:
            messages = state["messages"]
            user_task = _extract_user_task(messages)
            feedback_prompt = f"""
                Here is a reminder of what is the user requested: {user_task}
                Examine the previous executions, reaosning, and solutions.
                Critic harshly on what could be improved?
                Be specific and constructive.
                Think hard what are missing to solve the task.
                No question asked, just feedbacks.
                """
            feedback = llm.invoke([*messages, HumanMessage(content=feedback_prompt)])

            state["messages"].append(
                HumanMessage(
                    content=(
                        "Wait... this is not enough to solve the task. "
                        f"Here are some feedbacks for improvement:\n{feedback.content}"
                    )
                )
            )
            state["critic_count"] = critic_count + 1
            state["next_step"] = "generate"
        else:
            state["next_step"] = "end"

        return state

    return self_critic_node
