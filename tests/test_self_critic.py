"""Tests for loom.core.self_critic node."""

from langchain_core.messages import AIMessage, HumanMessage

from loom.core.self_critic import make_self_critic_node


def make_state(messages, critic_count=0):
    return {
        "messages": list(messages),
        "next_step": None,
        "hitl_pending": None,
        "critic_count": critic_count,
        "reject_comment": None,
    }


class TestSelfCriticNode:
    def test_increments_counter_and_routes_to_generate(self, make_fake_llm):
        llm = make_fake_llm([AIMessage(content="add error handling")])
        node = make_self_critic_node(llm, max_critic_rounds=2)

        state = make_state([HumanMessage(content="analyze data")])
        result = node(state)

        assert result["critic_count"] == 1
        assert result["next_step"] == "generate"
        # Feedback appended as HumanMessage
        last = result["messages"][-1]
        assert isinstance(last, HumanMessage)
        assert "feedbacks for improvement" in last.content
        # User task reminder is part of the critic prompt sent to the LLM
        critic_prompt = str(llm.calls[0][-1].content)
        assert "analyze data" in critic_prompt

    def test_exits_after_max_rounds(self, make_fake_llm):
        llm = make_fake_llm([AIMessage(content="more feedback")])
        node = make_self_critic_node(llm, max_critic_rounds=2)

        state = make_state([HumanMessage(content="task")], critic_count=2)
        result = node(state)

        assert result["next_step"] == "end"
        assert result["critic_count"] == 2  # unchanged
        # No feedback message appended on exit
        assert len(result["messages"]) == 1

    def test_loop_generates_n_critiques(self, make_fake_llm):
        llm = make_fake_llm([AIMessage(content=f"critique {i}") for i in range(3)])
        node = make_self_critic_node(llm, max_critic_rounds=3)

        state = make_state([HumanMessage(content="task")])
        # N entries produce N critiques, each routing back to generate
        for expected_count in range(1, 4):
            state = node(state)
            assert state["next_step"] == "generate"
            assert state["critic_count"] == expected_count

        # The (N+1)-th entry (critic_count == max) exits the loop
        state = node(state)
        assert state["next_step"] == "end"
        assert state["critic_count"] == 3

        # LLM invoked exactly max_critic_rounds times
        assert len(llm.calls) == 3
