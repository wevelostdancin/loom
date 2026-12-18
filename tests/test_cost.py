"""Tests for WP6 token tracking (plan §2 WP6).

Covers: token extraction from LLM responses (exact usage and the estimated
fallback), the :class:`CostTrackingLLM` wrapper on fake LLMs, provider
detection, the store aggregate (``get_cost_summary``), the
``GET /sessions/{id}/cost`` endpoint and the runner-service wiring that lands
token usage in the ``costs`` table on a fake run. No USD is computed.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage

import loom.server.api as api_module
from loom.core.config import LoomConfig
from loom.llm.cost import (
    CostTrackingLLM,
    UsageRecord,
    detect_provider,
    estimate_tokens,
    extract_usage,
    render_usage_summary,
)
from loom.queue.worker import run_once
from loom.server.api import create_app
from loom.server.runner_service import SessionRunnerService
from loom.store import SessionStore
from tests.conftest import FakeLLM
from tests.support.fake_step_runner import FakeStepRunner, graph_config, make_data_dir
from tests.test_api import ANALYSIS_YAML, wait_for_status

# --- usage extraction (WP6: usage → estimated fallback) -----------------------


class TestExtractUsage:
    """``extract_usage`` across the LangChain-норма usage shapes."""

    def test_usage_metadata(self) -> None:
        response = AIMessage(
            content="ok",
            usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        )
        assert extract_usage(response) == UsageRecord(10, 5, estimated=False)

    def test_openai_style_additional_kwargs(self) -> None:
        response = AIMessage(
            content="ok", additional_kwargs={"usage": {"prompt_tokens": 7, "completion_tokens": 3}}
        )
        assert extract_usage(response) == UsageRecord(7, 3, estimated=False)

    def test_response_metadata_usage(self) -> None:
        response = AIMessage(
            content="ok", response_metadata={"usage": {"input_tokens": 4, "output_tokens": 2}}
        )
        assert extract_usage(response) == UsageRecord(4, 2, estimated=False)

    def test_no_usage_returns_none(self) -> None:
        assert extract_usage(AIMessage(content="ok")) is None

    def test_usage_metadata_with_openai_keys(self) -> None:
        """B21: prompt_tokens/completion_tokens in usage_metadata are usage too."""
        # A plain response: LangChain's AIMessage validates usage_metadata's
        # keys, so a provider that emits OpenAI keys there is seen after parsing.
        response = SimpleNamespace(
            content="ok", usage_metadata={"prompt_tokens": 1200, "completion_tokens": 300}
        )
        assert extract_usage(response) == UsageRecord(1200, 300, estimated=False)

    def test_usage_attribute_with_token_attributes(self) -> None:
        """B22: Anthropic-style .usage is a usage block, not None."""
        response = SimpleNamespace(
            content="ok", usage=SimpleNamespace(input_tokens=6, output_tokens=2)
        )
        assert extract_usage(response) == UsageRecord(6, 2, estimated=False)

    def test_estimate_tokens_chars_over_four(self) -> None:
        assert estimate_tokens("a" * 40) == 10
        assert estimate_tokens("") == 0

    def test_estimate_tokens_non_ascii_uses_the_denser_rate(self) -> None:
        """B19: Cyrillic/CJK must not be priced at the Latin chars/4 rate."""
        cyrillic = "Дифференциальный экспрессионный анализ успешно завершён. " * 6
        assert len(cyrillic) == 342
        # 306 non-ASCII chars /2 + 36 spaces and dots /4 — same as compaction.
        assert estimate_tokens(cyrillic) == 162
        assert estimate_tokens("ж" * 400) == 200


class TestCostTrackingLLM:
    """The wrapper on fake LLMs: exact usage, estimated fallback, delegation."""

    def test_reports_exact_usage(self) -> None:
        calls: list[tuple[str, int, int]] = []
        inner = FakeLLM(
            [
                AIMessage(
                    content="ok",
                    usage_metadata={"input_tokens": 100, "output_tokens": 40, "total_tokens": 140},
                )
            ]
        )
        wrapper = CostTrackingLLM(
            inner, provider="Anthropic", on_usage=lambda p, i, o: calls.append((p, i, o))
        )
        wrapper.invoke([HumanMessage(content="hi")])
        assert calls == [("Anthropic", 100, 40)]
        assert wrapper.last_record is not None
        assert wrapper.last_record.estimated is False

    def test_estimated_without_usage(self) -> None:
        calls: list[tuple[str, int, int]] = []
        # 16 chars of prompt and 16 chars of completion → 4 + 4 estimated tokens.
        inner = FakeLLM([AIMessage(content="abcdefgh" * 2)])
        wrapper = CostTrackingLLM(
            inner, provider="Ollama", on_usage=lambda p, i, o: calls.append((p, i, o))
        )
        wrapper.invoke([HumanMessage(content="abcd" * 4)])
        assert calls == [("Ollama", 4, 4)]
        assert wrapper.last_record is not None
        assert wrapper.last_record.estimated is True

    def test_an_image_block_is_not_estimated_as_zero(self) -> None:
        """B23: a base64 image priced at 0 tokens lets a huge prompt pass free."""
        image = {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64," + "A" * 100_000},
        }
        calls: list[tuple[str, int, int]] = []
        wrapper = CostTrackingLLM(
            FakeLLM([AIMessage(content="ok")]),
            provider="OpenAI",
            on_usage=lambda p, i, o: calls.append((p, i, o)),
        )
        wrapper.invoke([HumanMessage(content=[{"type": "text", "text": "what is this"}, image])])

        assert wrapper.last_record is not None
        assert wrapper.last_record.estimated is True
        assert wrapper.last_record.input_tokens >= 1_000
        assert calls == [("OpenAI", wrapper.last_record.input_tokens, 0)]

    def test_a_tool_only_response_estimates_the_call_args(self) -> None:
        """B24: empty answer text does not mean zero output tokens."""
        reply = AIMessage(
            content="",
            tool_calls=[{"name": "write_file", "args": {"content": "x" * 400}, "id": "call_1"}],
        )
        wrapper = CostTrackingLLM(FakeLLM([reply]), provider="OpenAI", on_usage=lambda *_: None)
        wrapper.invoke([HumanMessage(content="write it")])

        assert wrapper.last_record is not None
        assert wrapper.last_record.estimated is True
        assert wrapper.last_record.output_tokens >= 100

    def test_delegates_unknown_attributes(self) -> None:
        inner = FakeLLM([AIMessage(content="ok")])
        wrapper = CostTrackingLLM(inner, provider="X", on_usage=lambda *_: None)
        assert wrapper.calls == []  # FakeLLM.calls seen through the wrapper

    def test_getattr_no_recursion_before_inner_or_on_dunder(self) -> None:
        """T11.4: __getattr__ raises AttributeError instead of recursing.

        Before ``__init__`` sets ``_inner`` (e.g. during unpickling) and for
        dunder protocol lookups (pickle/copy), delegation must not recurse.
        """
        bare = CostTrackingLLM.__new__(CostTrackingLLM)  # __init__ not run
        with pytest.raises(AttributeError):
            _ = bare._inner
        with pytest.raises(AttributeError):
            _ = bare.__deepcopy__

        # After init: normal delegation still works, dunders stay undelegated.
        wrapper = CostTrackingLLM(
            FakeLLM([AIMessage(content="ok")]), provider="X", on_usage=lambda *_: None
        )
        assert wrapper.calls == []
        with pytest.raises(AttributeError):
            _ = wrapper.__deepcopy__


# --- provider detection (WP6) --------------------------------------------------


class TestDetectProvider:
    """Provider labels for the ``costs`` table; unknown names default to Ollama."""

    def test_detect_provider(self) -> None:
        assert detect_provider("claude-3-5-sonnet-20241022") == "Anthropic"
        assert detect_provider("gpt-4o") == "OpenAI"
        assert detect_provider("anything", "Groq") == "Groq"
        assert detect_provider("llama3:8b") == "Ollama"


# --- store aggregate (WP6: get_cost_summary) -----------------------------------


@pytest.fixture()
def store(tmp_path) -> SessionStore:
    return SessionStore(str(tmp_path / "loom.db"))


class TestGetCostSummary:
    """``SessionStore.get_cost_summary`` aggregation (§11)."""

    def test_empty_session_yields_zeros(self, store: SessionStore) -> None:
        assert store.get_cost_summary("s1") == {
            "by_provider": {},
            "total_compute_seconds": 0.0,
        }

    def test_aggregates_by_provider(self, store: SessionStore) -> None:
        store.create_session("s1", source="interactive")
        store.add_cost("s1", "Anthropic", 1000, 500, compute_seconds=0.0)
        store.add_cost("s1", "Anthropic", 800, 200, compute_seconds=0.0)
        store.add_cost("s1", "compute", 0, 0, compute_seconds=3.5)
        summary = store.get_cost_summary("s1")
        assert summary["by_provider"]["Anthropic"] == {
            "input_tokens": 1800,
            "output_tokens": 700,
            "calls": 2,
        }
        # T11.2: the compute pseudo-provider is not LLM usage — excluded
        # from by_provider, but its seconds still count toward the total.
        assert "compute" not in summary["by_provider"]
        assert summary["total_compute_seconds"] == pytest.approx(3.5)


class TestRenderUsageSummary:
    """Markdown usage section body for the WP5 report (tokens only)."""

    def test_empty_summary(self) -> None:
        assert render_usage_summary({"by_provider": {}}) == "_No LLM usage recorded._"

    def test_renders_providers_and_totals(self) -> None:
        summary = {
            "by_provider": {"Anthropic": {"input_tokens": 1500, "output_tokens": 800, "calls": 2}},
            "total_compute_seconds": 5.5,
        }
        text = render_usage_summary(summary)
        assert "- `Anthropic`: 1500 in / 800 out tokens (2 calls)" in text
        assert "compute time: 5.5 s" in text
        assert "cost" not in text.lower()


# --- HTTP endpoint (WP6: GET /sessions/{id}/cost) -------------------------------


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> TestClient:
    """App client with nextflow mocked as available and a tmp db (cf. test_api)."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    return TestClient(create_app(config))


class TestCostEndpoint:
    """``GET /sessions/{id}/cost``: 404 / zeros / aggregate."""

    def test_unknown_session_404(self, client: TestClient) -> None:
        assert client.get("/sessions/nope/cost").status_code == 404

    def test_empty_session_returns_zeros(self, client: TestClient) -> None:
        session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
        response = client.get(f"/sessions/{session_id}/cost")
        assert response.status_code == 200
        assert response.json() == {
            "session_id": session_id,
            "by_provider": [],
            "total_compute_seconds": 0.0,
        }

    def test_with_records_returns_aggregate(self, client: TestClient) -> None:
        session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
        store: SessionStore = client.app.state.store  # type: ignore[attr-defined]
        store.add_cost(session_id, "Anthropic", 1000, 500, compute_seconds=0.0)
        store.add_cost(session_id, "compute", 0, 0, compute_seconds=2.5)
        response = client.get(f"/sessions/{session_id}/cost")
        assert response.status_code == 200
        body = response.json()
        # T11.2: the compute pseudo-provider is not LLM usage — excluded from
        # by_provider, but its seconds still count toward the total.
        assert body["by_provider"] == [
            {"llm_provider": "Anthropic", "input_tokens": 1000, "output_tokens": 500, "calls": 1},
        ]
        assert "total_cost_usd" not in body
        assert body["total_compute_seconds"] == pytest.approx(2.5)


# --- runner integration (WP6: costs land in the table on a fake run) ------------


class TestRunnerWritesCosts:
    """The service wraps the session LLM and records compute time (WP6)."""

    @pytest.mark.slow
    def test_fake_run_writes_costs(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
        monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
        make_data_dir(tmp_path)
        config = graph_config(tmp_path)
        app = create_app(config)
        app.state.service = SessionRunnerService(  # type: ignore[attr-defined]
            app.state.store,
            config,
            llm=FakeLLM([AIMessage(content="<solution>ok</solution>")]),
            step_runner=FakeStepRunner(trace=True),
        )
        client = TestClient(app)
        session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
        accepted = client.post(
            f"/sessions/{session_id}/task",
            json={"analysis_yaml": ANALYSIS_YAML, "data_dir": str(tmp_path / "data")},
        )
        assert accepted.status_code == 200
        # T5.1: the task is queued — the worker dispatches it.
        assert run_once(app.state.store, app.state.service, config)
        wait_for_status(app.state.store, session_id, {"done"})

        # _execute records compute_seconds in its finally block, just after the
        # terminal status becomes visible; wait for that best-effort row rather
        # than racing it on a fast CI runner.
        deadline = time.monotonic() + 2.0
        summary = app.state.store.get_cost_summary(session_id)
        while summary["total_compute_seconds"] <= 0.0 and time.monotonic() < deadline:
            time.sleep(0.01)
            summary = app.state.store.get_cost_summary(session_id)
        # A deterministic plan run consults no model: no provider row at all.
        # (An interactive agent session records its LLM calls; the driver is
        # the one path that must not.)
        assert summary["by_provider"] == {}
        assert "total_cost_usd" not in summary
        # One compute_seconds row per drive (start → done); T11.2: it is not
        # LLM usage, so it never shows up in by_provider.
        assert "compute" not in summary["by_provider"]
        assert summary["total_compute_seconds"] > 0.0

        # The endpoint serves the same aggregate.
        body = client.get(f"/sessions/{session_id}/cost").json()
        assert "total_cost_usd" not in body
        assert body["total_compute_seconds"] == pytest.approx(summary["total_compute_seconds"])
