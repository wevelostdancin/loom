"""WP8 tests: pure UI logic (web/ui_logic.py) + Gradio smoke (plan §2 WP8).

Layers:
- pure functions (SSE parsing, HITL cards, verdict/batch formatting) — no
  gradio required, run everywhere;
- graph model — pure ``graph_model`` topology/status unit tests, plus a
  plotly-guarded ``graph_figure`` smoke (WP8 Studio redesign);
- integration — ui_logic against the real API app via ``TestClient`` (fake
  LLM + fake runner, same pattern as tests/test_api.py) and via
  ``LoomApiClient`` on httpx transports;
- smoke — the Gradio app builds (skipped when the ``web`` extra is absent).
"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

import loom.server.api as api_module
from loom.core.config import LoomConfig
from loom.queue.worker import run_once
from loom.server.api import create_app
from loom.server.runner_service import RunResult, SessionRunnerService
from tests.conftest import FakeLLM
from web.api_client import API_URL_ENV, ApiError, LoomApiClient, api_url_from_env
from web.gradio_demo import SESSION_OUTPUT_ORDER
from web.ui_logic import (
    NODE_DONE,
    NODE_ERROR,
    NODE_IDLE,
    NODE_RUNNING,
    NODE_WAITING_HITL,
    HitlCard,
    SseEvent,
    SseParser,
    approve_payload,
    batch_dashboard,
    batch_items_rows,
    cost_markdown,
    event_to_chat_line,
    extract_artifact_key,
    graph_model,
    history_markdown,
    is_terminal_status,
    node_status_label,
    parse_sse_text,
    pending_to_card,
    reject_payload,
    stage_panel,
    status_emoji,
    verdict_card,
    verdict_from_report,
)

ANALYSIS_YAML = """\
schema_version: 1
pipeline: rnaseq-de-rice
session: sess_ui_test
inputs:
  fastq_dir: /data/raw/
  samplesheet: /data/samples.csv
parameters:
  contrast: stress_vs_control
follow_up: null
"""

REPORT_MD = """\
# Report

## Verdict

**reproduced** — all metrics met

## Metrics vs thresholds

| metric | value | threshold |
|---|---|---|

## Artifacts

- `report`: `sess/report.md`
- `ro_crate`: `sess/ro-crate/`
"""

COST = {
    "session_id": "s1",
    "by_provider": [
        {"llm_provider": "Anthropic", "input_tokens": 100, "output_tokens": 50, "calls": 2}
    ],
    "total_compute_seconds": 42.5,
}

#: Session-tab output-tuple contract (Subtask B): the pre-redesign outputs plus
#: ``graph`` (live ``gr.Plot``), ``status_bar`` (``gr.HTML``) and ``log`` (the
#: filtered event-log ``gr.Markdown``) appended — see
#: :data:`web.gradio_demo.SESSION_OUTPUT_ORDER`.
EXPECTED_SESSION_OUTPUTS: tuple[str, ...] = (
    "chat",
    "state",
    "session_id",
    "stages",
    "hitl_acc",
    "hitl_md",
    "choice",
    "verdict",
    "report",
    "cost",
    "sessions",
    "history",
    "graph",
    "status_bar",
    "log",
)

#: Session-tab handler names whose output arity must match the contract above.
_SESSION_HANDLERS = {"_send", "_approve", "_reject", "_open_session", "_pump"}


def fake_runner_fn(request, nextflow_config, *, run_id, work_dir, resume) -> RunResult:
    """Instant fake launch (no Nextflow, no markers) — same shape as test_api."""
    return RunResult(run_id=run_id, work_dir=work_dir, exit_code=0)


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> TestClient:
    """App client with a fake LLM + fake runner (never a real provider/Nextflow)."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(api_module, "check_nextflow", lambda config: "24.04.0", raising=True)
    config = LoomConfig(db_path=str(tmp_path / "loom.db"))
    app = create_app(config)
    app.state.service = SessionRunnerService(
        app.state.store,
        config,
        llm=FakeLLM([AIMessage(content="<solution>ok</solution>")]),
        runner_fn=fake_runner_fn,
    )
    return TestClient(app)


def wait_for_status(store: Any, session_id: str, statuses: set[str], timeout: float = 10.0) -> str:
    """Poll the store until the session reaches one of ``statuses``."""
    deadline = time.time() + timeout
    status = ""
    while time.time() < deadline:
        status = store.get_session(session_id)["status"]
        if status in statuses:
            return status
        time.sleep(0.05)
    raise AssertionError(f"status did not reach {statuses}: last={status!r}")


# ---------------------------------------------------------------------------
# SSE parsing (WP3, §8)
# ---------------------------------------------------------------------------


def test_sse_parser_handles_split_chunks() -> None:
    """An event block split between chunks is still decoded exactly once."""
    parser = SseParser()
    assert parser.feed("id: 1\nevent: st") == []
    events = parser.feed('age\ndata: {"node": "plan"}\n\n')
    assert events == [SseEvent(seq=1, kind="stage", data={"node": "plan"})]


def test_sse_parser_ignores_comments_and_empty_blocks() -> None:
    """Keep-alive comments (§8) produce no events."""
    parser = SseParser()
    assert parser.feed(": keep-alive\n\n: ping\n\n") == []
    assert parser.feed("\n\n") == []


def test_sse_parser_multiline_and_non_json_data() -> None:
    """Multi-line data joins with newlines; non-JSON payloads land in ``raw``."""
    events = parse_sse_text("event: x\ndata: line1\ndata: line2\n\nid: 7\ndata: not-json\n\n")
    assert events[0].data == {"raw": "line1\nline2"}
    assert events[1] == SseEvent(seq=7, kind="message", data={"raw": "not-json"})


def test_sse_parser_non_dict_json_becomes_raw() -> None:
    """A JSON array payload is kept as ``raw`` (the UI expects dict payloads)."""
    events = parse_sse_text("data: [1, 2]\n\n")
    assert events == [SseEvent(seq=None, kind="message", data={"raw": [1, 2]})]


# ---------------------------------------------------------------------------
# Stage panel (plan §2 WP8)
# ---------------------------------------------------------------------------


def test_stage_panel_marks_done_and_current() -> None:
    """Finished stages get ✅, the last seen one ⏳."""
    events = [
        SseEvent(seq=1, kind="stage", data={"node": "select_pipeline"}),
        SseEvent(seq=2, kind="stage", data={"node": "plan"}),
    ]
    panel = stage_panel(events)
    assert "✅" in panel and "⏳" in panel
    assert "`select_pipeline`" in panel and "`plan`" in panel


def test_stage_panel_empty_state() -> None:
    """Without stage events the panel shows a hint, not an empty string."""
    assert "появятся" in stage_panel([])


def test_stage_panel_terminal_markers() -> None:
    """Verdict/error events add terminal lines to the panel."""
    events = [
        SseEvent(seq=1, kind="stage", data={"node": "run_pipeline"}),
        SseEvent(seq=2, kind="verdict", data={"verdict": "reproduced"}),
        SseEvent(seq=3, kind="error", data={"error": "boom"}),
    ]
    panel = stage_panel(events)
    assert "Вердикт сформирован" in panel
    assert "Ошибка выполнения" in panel


# ---------------------------------------------------------------------------
# HITL cards (tech-spec §4)
# ---------------------------------------------------------------------------


def test_pending_to_card_pipeline_choice() -> None:
    """A fallback pending point becomes a card with the top-3 candidates (§7)."""
    pending = {
        "session_id": "s1",
        "type": "pipeline_choice",
        "content": {"candidates": ["a", "b", "c"], "task": "DE analysis"},
        "created_at": "2026-01-01T00:00:00Z",
    }
    card = pending_to_card(pending)
    assert card is not None
    assert card.hitl_type == "pipeline_choice"
    assert card.choices == ("a", "b", "c")
    assert "`a`" in card.body_markdown and "DE analysis" in card.body_markdown


def test_pending_to_card_plan_and_none() -> None:
    """Dict content renders as a JSON block; no pending → no card."""
    card = pending_to_card({"type": "plan", "content": {"steps": [1]}})
    assert card is not None
    assert card.title == "Утверждение плана"
    assert '"steps"' in card.body_markdown
    assert pending_to_card(None) is None
    assert pending_to_card({"type": "", "content": None}) is None


def test_approve_and_reject_payloads() -> None:
    """pipeline_choice fixes the chosen pipeline; others resume as-is (§4)."""
    card = HitlCard(hitl_type="pipeline_choice", title="t", body_markdown="", choices=("a", "b"))
    assert approve_payload(card) == {"type": "pipeline_choice", "content": {"pipeline": "a"}}
    assert approve_payload(card, choice="b") == {
        "type": "pipeline_choice",
        "content": {"pipeline": "b"},
    }
    plan_card = HitlCard(hitl_type="plan", title="t", body_markdown="")
    assert approve_payload(plan_card) == {"type": "plan", "content": {}}
    assert reject_payload(plan_card, "не тот контраст") == {
        "type": "plan",
        "comment": "не тот контраст",
    }


# ---------------------------------------------------------------------------
# Chat lines / verdict / cost (WP5 §12, WP6)
# ---------------------------------------------------------------------------


def test_event_to_chat_line_mapping() -> None:
    """Every UI-relevant kind maps to a line; pipeline_progress is dropped."""
    assert event_to_chat_line(SseEvent(1, "stage", {"node": "plan"})) is not None
    assert event_to_chat_line(SseEvent(2, "agent_step", {"node": "plan"})) is not None
    hitl = event_to_chat_line(SseEvent(3, "hitl_pending", {"type": "params"}))
    assert hitl is not None and "params" in hitl
    verdict = event_to_chat_line(SseEvent(4, "verdict", {"verdict": "reproduced"}))
    assert verdict is not None and "Воспроизведено" in verdict
    error = event_to_chat_line(SseEvent(5, "error", {"error": "boom"}))
    assert error is not None and "boom" in error
    done = event_to_chat_line(SseEvent(6, "done", {"status": "done"}))
    assert done is not None and "завершена" in done
    assert event_to_chat_line(SseEvent(7, "pipeline_progress", {"process": "x"})) is None


def test_verdict_card_with_report_and_cost() -> None:
    """The card carries the verdict label, RO-Crate key and the token table."""
    card = verdict_card("reproduced", REPORT_MD, COST)
    assert "✅ Воспроизведено" in card
    assert "sess/ro-crate/" in card
    assert "Anthropic" in card and "100" in card and "42.5" in card
    assert "$" not in card  # tokens only — no USD anywhere on the card
    assert "## Metrics vs thresholds" in card  # report shown as-is (§14.2)


def test_verdict_card_without_report_is_honest() -> None:
    """No report (API 404) → an explicit 'not generated yet' note, no fake."""
    card = verdict_card(None, None, None)
    assert "ещё не сформирован" in card


def test_extract_artifact_key_and_verdict_from_report() -> None:
    """Artifact keys and the verdict value are parsed from the report (§14.2)."""
    assert extract_artifact_key(REPORT_MD, "ro_crate") == "sess/ro-crate/"
    assert extract_artifact_key(REPORT_MD, "report") == "sess/report.md"
    assert extract_artifact_key(REPORT_MD, "missing") is None
    assert verdict_from_report(REPORT_MD) == "reproduced"
    assert verdict_from_report("no verdict here") is None


def test_cost_markdown() -> None:
    """The usage aggregate renders as a table plus token totals (WP6)."""
    markdown = cost_markdown(COST)
    assert "| Провайдер |" in markdown
    assert "Anthropic" in markdown and "100" in markdown
    assert "100 in / 50 out tokens" in markdown and "42.5" in markdown
    assert "$" not in markdown  # tokens only — no USD


# ---------------------------------------------------------------------------
# Batch dashboard (WP7, §9.1)
# ---------------------------------------------------------------------------


def test_batch_dashboard_aggregates_counts_and_items() -> None:
    """Counts and per-session rows are aggregated into one Markdown view."""
    status = {"batch_id": "b1", "total": 3, "counts": {"done": 1, "failed": 1, "pending": 1}}
    items = [
        {"session_id": "s1", "status": "done"},
        {"session_id": "s2", "status": "failed"},
        {"session_id": "s3", "status": "pending"},
    ]
    dashboard = batch_dashboard(status, items)
    assert "`b1`" in dashboard
    assert "✅ done: 1" in dashboard and "❌ failed: 1" in dashboard
    assert "`s1`" in dashboard and status_emoji("pending") in dashboard
    assert batch_items_rows(items) == [
        ["s1", "done", "✅"],
        ["s2", "failed", "❌"],
        ["s3", "pending", "⏳"],
    ]


def test_batch_dashboard_unknown_batch() -> None:
    """A 404 batch (status None) renders an honest 'not found' view."""
    assert "не найден" in batch_dashboard(None, None)
    assert status_emoji("mystery") == "•"


def test_history_markdown() -> None:
    """Session history lists ids or shows an empty-state hint."""
    assert "`abc`" in history_markdown(["abc"])
    assert "нет" in history_markdown([])


# ---------------------------------------------------------------------------
# Graph model (WP8 Studio: static topology + live status, tech-spec §4)
# ---------------------------------------------------------------------------


def _statuses(events: list[SseEvent], pending: dict[str, Any] | None = None) -> dict[str, str]:
    """Map every graph node id → its derived status for ``events``."""
    return {node.id: node.status for node in graph_model(events, pending).nodes}


def test_graph_model_status_transitions() -> None:
    """Nodes finish at ``done``; the last-seen node stays ``running`` (§4)."""
    statuses = _statuses(
        [
            SseEvent(1, "stage", {"node": "select_pipeline"}),
            SseEvent(2, "stage", {"node": "plan"}),
        ]
    )
    assert statuses["select_pipeline"] == NODE_DONE
    assert statuses["plan"] == NODE_RUNNING
    assert statuses["prepare_params"] == NODE_IDLE


def test_graph_model_subprocess_expansion() -> None:
    """Each distinct ``pipeline_progress`` process becomes a subprocess node (§8)."""
    model = graph_model(
        [
            SseEvent(1, "pipeline_progress", {"process": "FASTQC", "status": "running"}),
            SseEvent(
                2, "pipeline_progress", {"process": "FASTQC", "status": "completed", "tag": "s1"}
            ),
            SseEvent(3, "pipeline_progress", {"process": "ALIGN", "status": "running"}),
        ]
    )
    subprocess = {node.id: node for node in model.nodes if node.kind == "subprocess"}
    assert set(subprocess) == {"FASTQC", "ALIGN"}  # distinct processes only
    assert subprocess["FASTQC"].status == NODE_DONE
    assert subprocess["FASTQC"].detail == "s1"
    assert subprocess["ALIGN"].status == NODE_RUNNING
    assert any(edge.source == "run_pipeline" and edge.target == "FASTQC" for edge in model.edges)


def test_graph_model_gate_waiting_hitl() -> None:
    """``hitl_pending`` and the ``pending`` arg both flag the matching gate (§4)."""
    from_event = _statuses([SseEvent(1, "hitl_pending", {"type": "plan"})])
    assert from_event["approve_plan"] == NODE_WAITING_HITL
    from_pending = _statuses([], {"type": "pipeline_choice"})
    assert from_pending["approve_pipeline_choice"] == NODE_WAITING_HITL


def test_graph_model_error_on_current_node() -> None:
    """An ``error`` event marks the current (last-seen) node as failed (§4)."""
    statuses = _statuses(
        [
            SseEvent(1, "stage", {"node": "run_pipeline"}),
            SseEvent(2, "error", {"error": "boom"}),
        ]
    )
    assert statuses["run_pipeline"] == NODE_ERROR


def test_graph_status_helpers() -> None:
    """Status helpers expose Russian labels and terminal detection (§4)."""
    assert node_status_label(NODE_WAITING_HITL) == "ожидает подтверждения"
    assert is_terminal_status(NODE_DONE) and is_terminal_status(NODE_ERROR)
    assert not is_terminal_status(NODE_RUNNING)
    assert not is_terminal_status(NODE_IDLE)


# ---------------------------------------------------------------------------
# API URL resolution
# ---------------------------------------------------------------------------


def test_api_url_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """LOOM_API_URL overrides the default; the mapping form is injectable."""
    assert api_url_from_env({}) == "http://127.0.0.1:8000"
    assert api_url_from_env({API_URL_ENV: "http://localhost:9000"}) == "http://localhost:9000"
    monkeypatch.setenv(API_URL_ENV, "http://env-url:1")
    assert api_url_from_env() == "http://env-url:1"


# ---------------------------------------------------------------------------
# Integration: ui_logic against the real API app (fake LLM + fake runner)
# ---------------------------------------------------------------------------


def test_events_stream_parsed_by_ui_logic(client: TestClient) -> None:
    """The real SSE stream decodes into events; the stage panel fills up."""
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    assert (
        client.post(
            f"/sessions/{session_id}/task", json={"analysis_yaml": ANALYSIS_YAML}
        ).status_code
        == 200
    )
    # T5.1: the task is queued — the worker dispatches it.
    assert run_once(client.app.state.store, client.app.state.service, client.app.state.config)
    assert wait_for_status(client.app.state.store, session_id, {"done"}) == "done"

    with client.stream("GET", f"/sessions/{session_id}/events") as response:
        assert response.status_code == 200
        chunks: list[str] = list(response.iter_text())
    events = parse_sse_text("".join(chunks))
    kinds = {event.kind for event in events}
    assert {"stage", "done"} <= kinds
    assert stage_panel(events).count("✅") >= 1
    seqs = [event.seq for event in events if event.seq is not None]
    assert seqs == sorted(seqs)  # monotonic per §8


def test_pending_card_roundtrip_and_approve(client: TestClient) -> None:
    """pending → card → approve payload → POST approve (the UI's HITL path)."""
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    client.app.state.store.set_pending(session_id, "plan", json.dumps({"steps": ["qc", "align"]}))
    client.app.state.store.update_status(session_id, "waiting_hitl")

    pending = client.get(f"/sessions/{session_id}/pending").json()["pending"]
    card = pending_to_card(pending)
    assert card is not None and card.hitl_type == "plan"

    response = client.post(f"/sessions/{session_id}/approve", json=approve_payload(card))
    assert response.status_code == 200
    assert client.get(f"/sessions/{session_id}/pending").json()["pending"] is None
    # Subtask B: the session-tab handler consuming this round-trip emits the
    # extended output tuple (graph + status bar appended).
    assert SESSION_OUTPUT_ORDER == EXPECTED_SESSION_OUTPUTS


def test_pipeline_choice_card_roundtrip_and_approve(client: TestClient) -> None:
    """A fallback pending point approves with the human's pipeline choice (§7)."""
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    client.app.state.store.set_pending(
        session_id,
        "pipeline_choice",
        json.dumps({"candidates": ["rnaseq-de-rice", "other", "third"], "task": "DE rice"}),
    )
    client.app.state.store.update_status(session_id, "waiting_hitl")
    pending = client.get(f"/sessions/{session_id}/pending").json()["pending"]
    card = pending_to_card(pending)
    assert card is not None and card.choices[0] == "rnaseq-de-rice"

    payload = approve_payload(card, choice="rnaseq-de-rice")
    assert client.post(f"/sessions/{session_id}/approve", json=payload).status_code == 200
    # Subtask B: the extended session-tab output tuple contract.
    assert SESSION_OUTPUT_ORDER == EXPECTED_SESSION_OUTPUTS


def test_reject_roundtrip(client: TestClient) -> None:
    """pending → card → reject payload with a comment → POST reject (§4)."""
    session_id = client.post("/sessions", json={"task_text": "t"}).json()["session_id"]
    client.app.state.store.set_pending(session_id, "params", '{"min_quality": 25}')
    client.app.state.store.update_status(session_id, "waiting_hitl")

    pending = client.get(f"/sessions/{session_id}/pending").json()["pending"]
    card = pending_to_card(pending)
    assert card is not None
    response = client.post(
        f"/sessions/{session_id}/reject", json=reject_payload(card, "порог занижен")
    )
    assert response.status_code == 200
    # Subtask B: the extended session-tab output tuple contract.
    assert SESSION_OUTPUT_ORDER == EXPECTED_SESSION_OUTPUTS


def test_batch_aggregation_via_api(client: TestClient) -> None:
    """POST /batch → status + items → batch_dashboard (the batch tab path)."""
    created = client.post("/batch", json={"analysis_yamls": [ANALYSIS_YAML, ANALYSIS_YAML]})
    assert created.status_code == 201
    batch_id = created.json()["batch_id"]

    status = client.get(f"/batch/{batch_id}").json()
    items = client.get(f"/batch/{batch_id}/items").json()
    dashboard = batch_dashboard(status, items["items"])
    assert "pending: 2" in dashboard
    assert len(batch_items_rows(items["items"])) == 2

    cancelled = client.post(f"/batch/{batch_id}/cancel").json()
    assert cancelled["cancelled"] == 2
    status_after = client.get(f"/batch/{batch_id}").json()
    assert "🚫 cancelled: 2" in batch_dashboard(status_after, items["items"])


# ---------------------------------------------------------------------------
# Integration: LoomApiClient over httpx transports
# ---------------------------------------------------------------------------


def test_api_client_against_test_client(client: TestClient) -> None:
    """The client the UI uses works against the real app (TestClient is an
    ``httpx.Client`` subclass — the exact injection point for tests)."""
    api = LoomApiClient(client=client)
    try:
        session_id = api.create_session(task_text="DE analysis of rice")
        assert len(session_id) == 32
        assert api.pending(session_id) is None
        assert api.report(session_id) is None  # honest 404 → None (WP5)
        cost = api.cost(session_id)
        assert "total_cost_usd" not in cost and cost["by_provider"] == []
        with pytest.raises(ApiError):
            api.pending("nope")
    finally:
        api.close()


def test_api_client_stream_events_via_mock_transport() -> None:
    """Raw SSE chunks flow through ``stream_events`` (parser feeds from them)."""
    sse_body = iter(
        [
            b'id: 1\nevent: stage\ndata: {"node": "plan"}\n\n',
            b': keep-alive\n\nid: 2\nevent: done\ndata: {"status": "done"}\n\n',
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/events")
        return httpx.Response(200, content=sse_body, headers={"content-type": "text/event-stream"})

    api = LoomApiClient(
        client=httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test")
    )
    events: list[SseEvent] = []
    parser = SseParser()
    for chunk in api.stream_events("s1", last_event_id=0):
        events.extend(parser.feed(chunk))
    assert [event.kind for event in events] == ["stage", "done"]
    assert events[1].data == {"status": "done"}


# ---------------------------------------------------------------------------
# API bearer token (P0: the API rejects token-protected routes without it)
# ---------------------------------------------------------------------------


def _recording_client(captured: list[httpx.Request]) -> httpx.Client:
    """MockTransport client that records requests and answers ``{}``."""

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={})

    return httpx.Client(transport=httpx.MockTransport(handler), base_url="http://loom.test")


def test_api_client_sends_bearer_token_from_argument() -> None:
    """A token argument puts ``Authorization: Bearer <t>`` on every request."""
    captured: list[httpx.Request] = []
    api = LoomApiClient(client=_recording_client(captured), token="s3cret")
    api.pipelines()
    assert captured[0].headers["Authorization"] == "Bearer s3cret"


def test_api_client_owned_client_carries_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """The internally created ``httpx.Client`` gets the header via ``headers=``."""
    captured: list[httpx.Request] = []
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={})

    def factory(**kwargs: Any) -> httpx.Client:
        assert kwargs["headers"] == {"Authorization": "Bearer owned-token"}
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "Client", factory)
    api = LoomApiClient(base_url="http://loom.test", token="owned-token")
    try:
        api.pipelines()
    finally:
        api.close()
    assert captured[0].headers["Authorization"] == "Bearer owned-token"


def test_api_client_token_falls_back_to_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Omitting ``token`` reads ``LOOM_API_TOKEN`` (compose sets it)."""
    monkeypatch.setenv("LOOM_API_TOKEN", "env-token")
    captured: list[httpx.Request] = []
    api = LoomApiClient(client=_recording_client(captured))
    api.pipelines()
    assert captured[0].headers["Authorization"] == "Bearer env-token"


def test_api_client_no_token_sends_no_authorization(monkeypatch: pytest.MonkeyPatch) -> None:
    """No token (and no env var) keeps requests unauthenticated, as before."""
    monkeypatch.delenv("LOOM_API_TOKEN", raising=False)
    captured: list[httpx.Request] = []
    api = LoomApiClient(client=_recording_client(captured))
    api.pipelines()
    assert "Authorization" not in captured[0].headers


def test_api_client_blank_token_is_no_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty/whitespace token means "no auth", not ``Bearer ``."""
    monkeypatch.delenv("LOOM_API_TOKEN", raising=False)
    captured: list[httpx.Request] = []
    api = LoomApiClient(client=_recording_client(captured), token="   ")
    api.pipelines()
    assert "Authorization" not in captured[0].headers


def test_api_client_token_does_not_leak_through_shared_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two clients share one injected httpx client: only the token holder authenticates."""
    monkeypatch.delenv("LOOM_API_TOKEN", raising=False)
    captured: list[httpx.Request] = []
    shared = _recording_client(captured)
    with_token = LoomApiClient(client=shared, token="leaky")
    without_token = LoomApiClient(client=shared)

    with_token.pipelines()
    without_token.pipelines()

    assert captured[0].headers["Authorization"] == "Bearer leaky"
    assert "Authorization" not in captured[1].headers
    # The injected client's own default headers were never mutated.
    assert "Authorization" not in shared.headers


def test_api_client_stream_events_carries_token() -> None:
    """SSE streaming passes the auth header per request too."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=iter([b"data: ok\n\n"]))

    api = LoomApiClient(
        client=httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test"),
        token="stream-token",
    )
    assert "".join(api.stream_events("s1", last_event_id=3)) == "data: ok\n\n"
    assert seen[0].headers["Authorization"] == "Bearer stream-token"
    assert seen[0].headers["Last-Event-ID"] == "3"


def test_api_client_injected_client_gets_authorization() -> None:
    """An injected client keeps its own headers and also carries the token."""
    captured: list[httpx.Request] = []
    client = _recording_client(captured)
    client.headers["X-Injected"] = "1"
    api = LoomApiClient(client=client, token="injected-token")
    api.pipelines()
    request = captured[0]
    assert request.headers["Authorization"] == "Bearer injected-token"
    assert request.headers["X-Injected"] == "1"


# ---------------------------------------------------------------------------
# Gradio launch: API token forwarding + basic auth from LOOM_UI_* (no gradio)
# ---------------------------------------------------------------------------


class _RecordingDemo:
    """Stand-in for ``gr.Blocks`` capturing the ``launch`` kwargs."""

    def __init__(self) -> None:
        self.launch_kwargs: dict[str, Any] = {}

    def launch(self, **kwargs: Any) -> None:
        self.launch_kwargs = kwargs


def test_run_demo_forwards_api_token_and_basic_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``run_demo`` forwards the API token and enables Gradio basic auth."""
    from web import gradio_demo

    demo = _RecordingDemo()
    built: dict[str, Any] = {}

    def fake_build(api_url: str | None = None, api_token: str | None = None) -> _RecordingDemo:
        built["api_url"] = api_url
        built["api_token"] = api_token
        return demo

    monkeypatch.setattr(gradio_demo, "build_demo", fake_build)
    monkeypatch.setenv("LOOM_UI_USER", "loom")
    monkeypatch.setenv("LOOM_UI_PASSWORD", "s3cret")

    gradio_demo.run_demo("http://api.test", host="0.0.0.0", port=7861, api_token="api-token")

    assert built == {"api_url": "http://api.test", "api_token": "api-token"}
    assert demo.launch_kwargs["auth"] == ("loom", "s3cret")
    assert demo.launch_kwargs["server_name"] == "0.0.0.0"
    assert demo.launch_kwargs["server_port"] == 7861


def test_run_demo_without_credentials_has_no_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    """Current default is preserved: no ``auth`` object without credentials."""
    from web import gradio_demo

    demo = _RecordingDemo()

    def fake_build(api_url: str | None = None, api_token: str | None = None) -> _RecordingDemo:
        return demo

    monkeypatch.setattr(gradio_demo, "build_demo", fake_build)
    monkeypatch.delenv("LOOM_UI_USER", raising=False)
    monkeypatch.delenv("LOOM_UI_PASSWORD", raising=False)
    monkeypatch.delenv("LOOM_API_TOKEN", raising=False)

    gradio_demo.run_demo("http://api.test")

    assert "auth" not in demo.launch_kwargs


# ---------------------------------------------------------------------------
# Smoke: the Gradio app builds (skipped without the `web` extra)
# ---------------------------------------------------------------------------


def test_graph_figure_smoke() -> None:
    """Smoke: ``graph_figure`` returns a plotly Figure with traces (skip w/o plotly)."""
    go = pytest.importorskip("plotly.graph_objects")
    from web.graph_view import graph_figure

    model = graph_model([SseEvent(1, "stage", {"node": "select_pipeline"})])
    figure = graph_figure(model)
    assert isinstance(figure, go.Figure)
    assert len(figure.data) > 0


def test_gradio_demo_builds() -> None:
    """Smoke (plan §2 WP8): the Blocks app assembles against a dummy API URL."""
    gradio = pytest.importorskip("gradio")
    from web.gradio_demo import build_demo

    demo = build_demo("http://127.0.0.1:8000")
    assert isinstance(demo, gradio.Blocks)
    assert SESSION_OUTPUT_ORDER == EXPECTED_SESSION_OUTPUTS
    # every session-tab handler must emit the documented output tuple
    handlers = [
        block
        for block in demo.fns.values()
        if getattr(block.fn, "__name__", "") in _SESSION_HANDLERS
    ]
    assert handlers, "no session-tab handlers registered"
    for handler in handlers:
        assert len(handler.outputs) == len(SESSION_OUTPUT_ORDER)
