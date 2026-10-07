"""Shared test fixtures: a minimal fake LLM for graph tests."""

import pytest
from langchain_core.messages import AIMessage


class FakeLLM:
    """Minimal LLM stand-in with an ``invoke(messages)`` method.

    Returns scripted responses in order; when the script is exhausted, the
    last response is repeated. Records every call for assertions.
    """

    def __init__(self, responses: list[AIMessage]):
        if not responses:
            raise ValueError("FakeLLM needs at least one response")
        self._responses = list(responses)
        self.calls: list[list] = []

    def invoke(self, messages, **kwargs) -> AIMessage:
        self.calls.append(messages)
        if len(self._responses) > 1:
            return self._responses.pop(0)
        return self._responses[0]


@pytest.fixture
def make_fake_llm():
    """Factory fixture: ``make_fake_llm([AIMessage(...), ...])``."""

    def _factory(responses: list[AIMessage]) -> FakeLLM:
        return FakeLLM(responses)

    return _factory
