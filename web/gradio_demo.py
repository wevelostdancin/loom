"""Gradio demo for Loom — "Loom Studio" workspace (WP8, plan §2 WP8).

A thin shell over the HTTP API (tech-spec §9.3): the UI never imports the
loom core — all state comes from ``loom/server/api.py`` through
[web/api_client.py](api_client.py). Pure UI logic (SSE parsing, HITL cards,
verdict formatting, batch aggregation, the graph model) lives in
[web/ui_logic.py](ui_logic.py) and is tested without gradio.

Layout (VS Code-like, Russian UI language):

- **Activity bar** — a ``gr.Radio`` icon strip (Сессия · Batch · История ·
  Пайплайны) that toggles the sidebar panel.
- **Sidebar** — ``gr.Sidebar`` with one ``gr.Group`` per activity: the Session
  task composer, the Batch multi-input, the searchable History list and the
  Pipelines registry tree.
- **Main panel** — ``gr.Tabs``: **Граф** (live ``gr.Plot``, default) · Отчёт ·
  Вердикт · Стоимость · Лог.
- **Bottom panel** — ``gr.Accordion`` with the live event log and filter chips
  (§8 kinds stage/agent/hitl/error).
- **Status bar** — ``gr.HTML``: session id · status pill · provider · tokens ·
  compute time · SSE connection dot.

The module is importable **without** the ``web`` extra: gradio and
[web/graph_view.py](graph_view.py) (the only plotly importer) are imported
lazily inside :func:`build_demo`, so the pure render helpers stay testable in
environments that only install ``loom[dev]``.

Run: ``loom ui`` or ``python web/gradio_demo.py`` (requires
``pip install 'loom[web]'``). API base URL: ``LOOM_API_URL`` env var or the
``--api-url`` CLI option (default ``http://127.0.0.1:8000``).
"""

from __future__ import annotations

import html
import os
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

if __package__ in {None, ""}:  # direct `python web/gradio_demo.py` run
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import yaml

from web.api_client import ApiError, LoomApiClient, api_url_from_env
from web.ui_logic import (
    HitlCard,
    SseEvent,
    SseParser,
    approve_payload,
    batch_dashboard,
    batch_items_rows,
    cost_markdown,
    event_to_chat_line,
    graph_model,
    history_markdown,
    pending_to_card,
    reject_payload,
    stage_panel,
    verdict_card,
    verdict_from_report,
)

if TYPE_CHECKING:  # annotations only — gradio is imported lazily in build_demo
    import gradio as gr

__all__ = [
    "SESSION_OUTPUT_ORDER",
    "build_demo",
    "render_event_log",
    "render_pipelines",
    "render_status_bar",
    "run_demo",
    "ui_credentials_from_env",
]

#: Env vars for Gradio basic auth; both must be non-empty to enable it.
UI_USER_ENV = "LOOM_UI_USER"
UI_PASSWORD_ENV = "LOOM_UI_PASSWORD"


def ui_credentials_from_env(
    env: Mapping[str, str] | None = None,
) -> tuple[str, str] | None:
    """Read the optional Gradio basic-auth credentials from the environment.

    Args:
        env: Environment mapping; ``None`` → ``os.environ`` (kept injectable
            for tests).

    Returns:
        ``(user, password)`` when **both** are configured, else ``None`` —
        the demo stays unauthenticated (as before) without credentials.

    """
    source = os.environ if env is None else env
    user = source.get(UI_USER_ENV, "").strip()
    password = source.get(UI_PASSWORD_ENV, "")
    if user and password.strip():
        return (user, password)
    return None


#: Separator between several analysis.yaml payloads in the batch textbox.
_YAML_SEPARATOR_RE = re.compile(r"^\s*---\s*$", re.MULTILINE)

#: Chat message roles (gradio ≥5 ``type="messages"`` chatbot format).
_USER = "user"
_ASSISTANT = "assistant"

#: Placeholder for the stage panel before any stage event has arrived.
_STAGES_EMPTY = "_Этапы появятся после запуска задачи._"

#: LLM providers offered in the Session composer (display-only; the API reads
#: provider/keys from server env vars — see the limitation note in the panel).
_PROVIDER_CHOICES: tuple[str, ...] = (
    "OpenAI",
    "AzureOpenAI",
    "Anthropic",
    "Gemini",
    "Groq",
    "Ollama",
    "Custom",
)

#: Session-tab output tuple order shared by every session handler
#: (``_send``/``_approve``/``_reject``/``_open_session``/``_pump``). The
#: pre-redesign outputs come first; ``graph`` (live ``gr.Plot``), ``status_bar``
#: (``gr.HTML``) and ``log`` (filtered event log ``gr.Markdown``) are appended:
#: chat · state · session_id · stages · hitl_acc · hitl_md · choice · verdict ·
#: report · cost · sessions · history · graph · status_bar · log.
SESSION_OUTPUT_ORDER: tuple[str, ...] = (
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

#: Event-log filter chip → the SSE ``kind`` values it shows.
_LOG_FILTER_KINDS: dict[str, frozenset[str]] = {
    "stage": frozenset({"stage"}),
    "agent": frozenset({"agent_step"}),
    "hitl": frozenset({"hitl_pending"}),
    "error": frozenset({"error"}),
}

#: All log filter chips, selected by default.
_LOG_FILTER_ALL: tuple[str, ...] = ("stage", "agent", "hitl", "error")

#: Session-derived status → ``(emoji, Russian label)`` for the status pill (§11).
_STATUS_PILL: dict[str, tuple[str, str]] = {
    "idle": ("⚪", "ожидание"),
    "running": ("▶️", "выполняется"),
    "waiting_hitl": ("⏸", "ожидает подтверждения"),
    "done": ("✅", "готово"),
    "error": ("❌", "ошибка"),
}

#: Self-contained VS Code dark theme for the whole workspace.
_VSCODE_CSS = """
:root {
    --loom-bg: #1e1e1e;
    --loom-panel: #252526;
    --loom-bar: #333333;
    --loom-border: #3c3c3c;
    --loom-fg: #cccccc;
    --loom-accent: #007acc;
    --loom-mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
body, .gradio-container {
    background: var(--loom-bg) !important;
    color: var(--loom-fg) !important;
}
.gradio-container { max-width: 100% !important; }
.loom-activitybar {
    background: var(--loom-bar) !important;
    border-right: 1px solid var(--loom-border);
    min-width: 56px; max-width: 56px;
}
.loom-activity-icons .wrap { flex-direction: column !important; }
.loom-sidebar {
    background: var(--loom-panel) !important;
    border-right: 1px solid var(--loom-border);
}
.loom-panel { padding: 4px 8px; }
.loom-log, .loom-log code {
    font-family: var(--loom-mono) !important;
    font-size: 12.5px;
}
.loom-main { min-width: 0; }
.loom-statusbar {
    display: flex; align-items: center; gap: 14px;
    background: var(--loom-accent); color: #ffffff;
    padding: 4px 12px; font-size: 12px; font-family: var(--loom-mono);
}
.loom-statusbar code {
    background: rgba(0, 0, 0, 0.25); padding: 0 4px; border-radius: 3px;
}
.loom-sb-item { white-space: nowrap; }
.loom-pill { padding: 1px 8px; border-radius: 10px; background: rgba(0, 0, 0, 0.28); }
.loom-pill-done { background: #2e7d32; }
.loom-pill-error { background: #c62828; }
.loom-pill-running { background: #1565c0; }
.loom-pill-waiting_hitl { background: #ef6c00; }
.loom-dot {
    display: inline-block; width: 8px; height: 8px;
    border-radius: 50%; margin-right: 2px;
}
.loom-dot-on { background: #4caf50; box-shadow: 0 0 6px #4caf50; }
.loom-dot-off { background: #9e9e9e; }
"""


def _looks_like_analysis_yaml(text: str) -> bool:
    """True when the chat input parses as YAML with an explicit ``pipeline``."""
    try:
        parsed: Any = yaml.safe_load(text)
    except yaml.YAMLError:
        return False
    return isinstance(parsed, dict) and "pipeline" in parsed


def _split_yamls(text: str) -> list[str]:
    """Split the batch textbox content into individual analysis.yaml payloads."""
    return [part.strip() for part in _YAML_SEPARATOR_RE.split(text) if part.strip()]


def _derive_status(state: Mapping[str, Any]) -> str:
    """Derive the session status pill value from the accumulated UI state.

    Args:
        state: Session UI state (see :func:`_new_state`).

    Returns:
        ``"waiting_hitl"`` while a HITL point is pending, the last terminal
        event kind (``"done"``/``"error"``), ``"running"`` once any event has
        arrived, otherwise ``"idle"``.

    Examples:
        >>> _derive_status({"events": [], "pending": None})
        'idle'

    """
    if state.get("pending"):
        return "waiting_hitl"
    terminal: str | None = None
    for event in state.get("events") or []:
        if event.kind == "done":
            terminal = "done"
        elif event.kind == "error":
            terminal = "error"
    if terminal is not None:
        return terminal
    if state.get("events"):
        return "running"
    return "idle"


def render_status_bar(state: Mapping[str, Any]) -> str:
    """Render the bottom status bar fragment (session · status · provider · …).

    Args:
        state: Session UI state; reads ``session_id``, ``pending``, ``events``,
            ``provider``, ``cost`` and ``sse_connected``.

    Returns:
        A self-contained HTML fragment styled by the VS Code-like CSS.

    Examples:
        >>> "loom-statusbar" in render_status_bar({"session_id": "s1"})
        True

    """
    session_id = state.get("session_id") or "—"
    status = _derive_status(state)
    emoji, label = _STATUS_PILL.get(status, ("⚪", status))
    provider = state.get("provider") or "—"
    cost = state.get("cost")
    if cost:
        tokens = sum(
            int(entry.get("input_tokens", 0)) + int(entry.get("output_tokens", 0))
            for entry in cost.get("by_provider") or []
        )
        compute = float(cost.get("total_compute_seconds") or 0.0)
        tokens_text = str(tokens)
        compute_text = f"{compute:.1f} s"
    else:
        tokens_text = "—"
        compute_text = "—"
    is_connected = bool(state.get("sse_connected"))
    dot_class = "loom-dot loom-dot-on" if is_connected else "loom-dot loom-dot-off"
    parts = [
        f'<span class="loom-sb-item">🧵 <code>{html.escape(str(session_id))}</code></span>',
        f'<span class="loom-pill loom-pill-{status}">{emoji} {label}</span>',
        f'<span class="loom-sb-item">🤖 {html.escape(str(provider))}</span>',
        f'<span class="loom-sb-item">🪙 {tokens_text}</span>',
        f'<span class="loom-sb-item">⏱ {compute_text}</span>',
        f'<span class="loom-sb-item"><span class="{dot_class}"></span> SSE</span>',
    ]
    return '<div class="loom-statusbar">' + "".join(parts) + "</div>"


def render_event_log(events: Sequence[SseEvent], filters: Sequence[str]) -> str:
    """Render the filtered live event log as Markdown bullet lines.

    Args:
        events: Decoded SSE events in stream order.
        filters: Selected filter chips (a subset of ``_LOG_FILTER_ALL``).

    Returns:
        Markdown bullets; an empty-state hint when nothing matches.

    Examples:
        >>> render_event_log([], ["stage"])
        '_Событий нет._'

    """
    kinds: set[str] = set()
    for name in filters:
        kinds |= _LOG_FILTER_KINDS.get(name, frozenset())
    lines: list[str] = []
    for event in events:
        if event.kind not in kinds:
            continue
        line = event_to_chat_line(event)
        if line:
            lines.append(f"- {line}")
    if not lines:
        return "_Событий нет._"
    return "\n".join(lines)


def render_pipelines(payload: Mapping[str, Any] | None) -> str:
    """Render the ``GET /pipelines`` registry listing as a Markdown tree.

    Args:
        payload: ``{"entries": [...], "errors": [...]}`` or ``None``.

    Returns:
        Markdown list of pipelines (name · analysis type · input types) plus any
        loader errors.

    Examples:
        >>> "Пайплайнов не найдено" in render_pipelines({"entries": []})
        True

    """
    if not payload:
        return "_Реестр не загружен._"
    entries = payload.get("entries") or []
    lines = ["**Реестр пайплайнов**", ""]
    if not entries:
        lines.append("_Пайплайнов не найдено._")
    for entry in entries:
        inputs = ", ".join(str(item) for item in entry.get("input_types") or [])
        lines.append(
            f"- `{entry.get('name', '?')}` ({entry.get('analysis_type', '?')}) — inputs: `{inputs}`"
        )
    errors = payload.get("errors") or []
    if errors:
        lines += ["", "**Ошибки загрузки:**", ""]
        for error in errors:
            lines.append(f"- `{error.get('path', '?')}`: {error.get('error', '')}")
    return "\n".join(lines)


def _session_choices(state: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Session-list dropdown choices: ``("● id", id)`` (active session marked ▶)."""
    active = state.get("session_id")
    choices: list[tuple[str, str]] = []
    for session_id in state.get("sessions") or []:
        marker = "▶" if session_id == active else "●"
        choices.append((f"{marker} {session_id}", session_id))
    return choices


def build_demo(api_url: str | None = None, api_token: str | None = None) -> gr.Blocks:
    """Build the Gradio Blocks application (no launch).

    Args:
        api_url: API base URL; ``None`` → :func:`api_url_from_env`.
        api_token: Bearer token for the API; ``None`` → ``LOOM_API_TOKEN``
            (see :class:`web.api_client.LoomApiClient`).

    Returns:
        The assembled ``gr.Blocks`` demo (call ``.launch()`` to serve it).

    """
    import gradio as gr

    from web.graph_view import graph_figure

    client = LoomApiClient(api_url or api_url_from_env(), token=api_token)

    # -- shared helpers --------------------------------------------------------

    def _outputs(
        history: list[dict[str, str]],
        state: dict[str, Any],
        *,
        stages: str | None = None,
        hitl_card: HitlCard | None = None,
        verdict: str | None = None,
        report: str | None = None,
        cost: str | None = None,
    ) -> tuple[Any, ...]:
        """Assemble the session-tab output tuple (order: ``SESSION_OUTPUT_ORDER``)."""
        if stages is not None:
            state["stages_md"] = stages
        if verdict is not None:
            state["verdict_md"] = verdict
        if report is not None:
            state["report_md"] = report
        if cost is not None:
            state["cost_md"] = cost
        if hitl_card is None:
            hitl_md = ""
            choice_update: Any = gr.update(visible=False, choices=[], value=None)
            acc_update: Any = gr.update(open=False)
        else:
            hitl_md = f"### ⏸ {hitl_card.title}\n\n{hitl_card.body_markdown}"
            choice_update = gr.update(
                visible=bool(hitl_card.choices),
                choices=list(hitl_card.choices),
                value=hitl_card.choices[0] if hitl_card.choices else None,
            )
            acc_update = gr.update(open=True, visible=True)
        events = state.get("events") or []
        filters = state.get("log_filters") or list(_LOG_FILTER_ALL)
        return (
            history,
            state,
            state.get("session_id") or "",
            state.get("stages_md") or _STAGES_EMPTY,
            acc_update,
            hitl_md,
            choice_update,
            state.get("verdict_md") or "",
            state.get("report_md") or "",
            state.get("cost_md") or "",
            gr.update(choices=_session_choices(state), value=state.get("session_id")),
            history_markdown(state.get("sessions") or []),
            graph_figure(graph_model(events, state.get("pending"))),
            render_status_bar(state),
            render_event_log(events, filters),
        )

    def _fetch_verdict(session_id: str, state: dict[str, Any]) -> tuple[str, str, str]:
        """Load report + cost and render the verdict card and the cost table (WP5/WP6)."""
        try:
            report_md: str | None = client.report(session_id)
            cost: dict[str, Any] | None = client.cost(session_id)
        except ApiError as exc:
            return f"⚠️ Не удалось загрузить отчёт/стоимость: {exc}", "", ""
        state["cost"] = cost
        verdict = state.get("verdict") or (verdict_from_report(report_md) if report_md else None)
        cost_view = cost or {}
        return verdict_card(verdict, report_md, cost), report_md or "", cost_markdown(cost_view)

    def _pump(history: list[dict[str, str]], state: dict[str, Any]) -> Iterator[tuple[Any, ...]]:
        """Stream session events into the UI until a pause or terminal status.

        A pending HITL point blocks the stream (§4): the card is shown and
        the pump returns; approve/reject re-enter the pump. On ``done`` the
        verdict card (report + cost) is fetched and the stream ends. Every event
        yield rebuilds the graph model and status bar for real-time updates.
        """
        session_id = state.get("session_id")
        if not session_id:
            yield _outputs(history, state, stages="_Сессия не создана._")
            return
        state["sse_connected"] = False
        try:
            pending = client.pending(session_id)
        except ApiError as exc:
            history.append({"role": _ASSISTANT, "content": f"❌ {exc}"})
            yield _outputs(history, state)
            return
        card = pending_to_card(pending)
        if card is not None:
            state["pending"] = pending
            yield _outputs(history, state, hitl_card=card)
            return
        parser = SseParser()
        events: list[SseEvent] = state.setdefault("events", [])
        state["pending"] = None
        state["sse_connected"] = True
        try:
            for chunk in client.stream_events(session_id, last_event_id=state.get("last_seq")):
                for event in parser.feed(chunk):
                    events.append(event)
                    if event.seq is not None:
                        state["last_seq"] = event.seq
                    line = event_to_chat_line(event)
                    if line:
                        history.append({"role": _ASSISTANT, "content": line})
                    if event.kind == "hitl_pending":
                        state["sse_connected"] = False
                        pending = client.pending(session_id)
                        state["pending"] = pending
                        yield _outputs(
                            history,
                            state,
                            stages=stage_panel(events),
                            hitl_card=pending_to_card(pending),
                        )
                        return
                    if event.kind == "verdict":
                        state["verdict"] = str(event.data.get("verdict") or "") or None
                    if event.kind == "done":
                        state["sse_connected"] = False
                        verdict_md, report_md, cost_md = _fetch_verdict(session_id, state)
                        yield _outputs(
                            history,
                            state,
                            stages=stage_panel(events),
                            verdict=verdict_md,
                            report=report_md,
                            cost=cost_md,
                        )
                        return  # verdict fetched once; skip the terminal refresh (T7.4b)
                    yield _outputs(history, state, stages=stage_panel(events))
        except ApiError as exc:
            history.append({"role": _ASSISTANT, "content": f"❌ {exc}"})
        state["sse_connected"] = False
        # Terminal refresh: after the stream ends, fetch the final verdict card.
        verdict_md, report_md, cost_md = _fetch_verdict(session_id, state)
        yield _outputs(
            history,
            state,
            stages=stage_panel(events),
            verdict=verdict_md,
            report=report_md,
            cost=cost_md,
        )

    # -- session tab handlers ----------------------------------------------------

    def _send(
        task_text: str, history: list[dict[str, str]], state: dict[str, Any]
    ) -> Iterator[tuple[Any, ...]]:
        """Create a session, submit the task and start the event pump."""
        history = list(history or [])
        state = dict(state or _new_state())
        text = (task_text or "").strip()
        if not text:
            history.append({"role": _ASSISTANT, "content": "Введите задачу или analysis.yaml."})
            yield _outputs(history, state)
            return
        history.append({"role": _USER, "content": text})
        is_yaml = _looks_like_analysis_yaml(text)
        try:
            session_id = (
                client.create_session(analysis_yaml=text)
                if is_yaml
                else client.create_session(task_text=text)
            )
        except ApiError as exc:
            history.append({"role": _ASSISTANT, "content": f"❌ {exc}"})
            yield _outputs(history, state)
            return
        state["session_id"] = session_id
        state["sessions"] = [*state.get("sessions", []), session_id]
        state["last_seq"] = None
        state["pending"] = None
        state["verdict"] = None
        state["cost"] = None
        state["cost_md"] = ""
        state["events"] = []
        history.append(
            {"role": _ASSISTANT, "content": f"🆕 Сессия `{session_id}` создана, запускаю…"}
        )
        yield _outputs(history, state)
        if is_yaml:
            try:
                client.submit_task(session_id, analysis_yaml=text)
            except ApiError as exc:
                history.append({"role": _ASSISTANT, "content": f"❌ {exc}"})
                yield _outputs(history, state)
                return
        else:
            # Text-only submission runs the selector (WP1) server-side; surface
            # any API error as-is.
            try:
                client.submit_task(session_id, task_text=text)
            except ApiError as exc:
                history.append({"role": _ASSISTANT, "content": f"❌ {exc}"})
                yield _outputs(history, state)
                return
        yield from _pump(history, state)

    def _approve(
        choice: str | None, history: list[dict[str, str]], state: dict[str, Any]
    ) -> Iterator[tuple[Any, ...]]:
        """Approve the pending HITL point and resume the pump (§4)."""
        history = list(history or [])
        state = dict(state or _new_state())
        card = pending_to_card(state.get("pending"))
        if card is None or not state.get("session_id"):
            history.append({"role": _ASSISTANT, "content": "⚠️ Нечего утверждать."})
            yield _outputs(history, state)
            return
        payload = approve_payload(card, choice=choice or None)
        try:
            client.approve(str(state["session_id"]), payload["type"], payload["content"])
        except ApiError as exc:
            history.append({"role": _ASSISTANT, "content": f"❌ {exc}"})
            yield _outputs(history, state)
            return
        state["pending"] = None
        history.append({"role": _ASSISTANT, "content": f"👍 Утверждено: {card.hitl_type}"})
        yield from _pump(history, state)

    def _reject(
        comment: str, history: list[dict[str, str]], state: dict[str, Any]
    ) -> Iterator[tuple[Any, ...]]:
        """Reject the pending HITL point with a comment and resume the pump (§4)."""
        history = list(history or [])
        state = dict(state or _new_state())
        card = pending_to_card(state.get("pending"))
        if card is None or not state.get("session_id"):
            history.append({"role": _ASSISTANT, "content": "⚠️ Нечего отклонять."})
            yield _outputs(history, state)
            return
        text = (comment or "").strip()
        if not text:
            history.append(
                {
                    "role": _ASSISTANT,
                    "content": "⚠️ Для отклонения нужен комментарий (что исправить).",
                }
            )
            yield _outputs(history, state)
            return
        payload = reject_payload(card, text)
        try:
            client.reject(str(state["session_id"]), payload["type"], payload["comment"])
        except ApiError as exc:
            history.append({"role": _ASSISTANT, "content": f"❌ {exc}"})
            yield _outputs(history, state)
            return
        state["pending"] = None
        history.append({"role": _ASSISTANT, "content": f"↩️ Отклонено: {card.hitl_type}"})
        yield from _pump(history, state)

    def _open_session(
        session_id: str, history: list[dict[str, str]], state: dict[str, Any]
    ) -> Iterator[tuple[Any, ...]]:
        """Reopen a session by id (history tab / batch drill-down): full replay."""
        history = list(history or [])
        state = dict(state or _new_state())
        session_id = (session_id or "").strip()
        if not session_id:
            history.append({"role": _ASSISTANT, "content": "⚠️ Укажите session_id."})
            yield _outputs(history, state)
            return
        state.update(
            {
                "session_id": session_id,
                "last_seq": None,
                "pending": None,
                "verdict": None,
                "cost": None,
                "cost_md": "",
                "events": [],
                "sessions": list(state.get("sessions") or []),
            }
        )
        if session_id not in state["sessions"]:
            state["sessions"] = [*state["sessions"], session_id]
        history.append({"role": _ASSISTANT, "content": f"📂 Открыта сессия `{session_id}`"})
        yield _outputs(history, state)
        yield from _pump(history, state)

    # -- workspace chrome handlers ----------------------------------------------

    def _toggle_panels(activity_value: str | None) -> tuple[Any, Any, Any, Any]:
        """Show the sidebar panel matching the selected activity (others hidden)."""
        active = activity_value or "session"
        return (
            gr.update(visible=active == "session"),
            gr.update(visible=active == "batch"),
            gr.update(visible=active == "history"),
            gr.update(visible=active == "pipelines"),
        )

    def _set_provider(value: str | None, state: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """Record the chosen provider and refresh the status bar."""
        state = dict(state or _new_state())
        state["provider"] = value
        return state, render_status_bar(state)

    def _filter_log(filters: list[str] | None, state: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """Apply the log filter chips and re-render the live event log."""
        state = dict(state or _new_state())
        selected = list(filters or [])
        state["log_filters"] = selected
        return state, render_event_log(state.get("events") or [], selected)

    def _filter_history(query: str, state: dict[str, Any]) -> str:
        """Render the session history filtered by a session-id substring."""
        sessions = list(state.get("sessions") or [])
        needle = (query or "").strip().lower()
        if needle:
            sessions = [session_id for session_id in sessions if needle in session_id.lower()]
        return history_markdown(sessions)

    # -- batch tab handlers (§9.1) ---------------------------------------------

    def _create_batch(yamls_text: str) -> tuple[str, str, list[list[str]], Any]:
        """``POST /batch`` from the textbox (payloads separated by ``---``)."""
        parts = _split_yamls(yamls_text or "")
        if not parts:
            return (
                "",
                "_Вставьте хотя бы один analysis.yaml (разделитель `---`)._",
                [],
                gr.Dropdown(),
            )
        try:
            created = client.create_batch(parts)
        except ApiError as exc:
            return "", f"❌ {exc}", [], gr.Dropdown()
        return _refresh_batch(str(created["batch_id"]))

    def _refresh_batch(batch_id: str) -> tuple[str, str, list[list[str]], Any]:
        """``GET /batch/{id}`` + items → dashboard markdown + rows + drill-down."""
        batch_id = (batch_id or "").strip()
        if not batch_id:
            return "", "_Укажите batch_id._", [], gr.Dropdown()
        try:
            status = client.batch_status(batch_id)
            items = client.batch_items(batch_id)
        except ApiError as exc:
            return batch_id, f"❌ {exc}", [], gr.Dropdown()
        item_list = items.get("items") or []
        rows = batch_items_rows(item_list)
        session_ids = [row[0] for row in rows]
        dropdown = gr.Dropdown(choices=session_ids, value=session_ids[0] if session_ids else None)
        return batch_id, batch_dashboard(status, item_list), rows, dropdown

    def _cancel_batch(batch_id: str) -> tuple[str, str, list[list[str]], Any]:
        """``POST /batch/{id}/cancel`` then refresh the dashboard (§9.1)."""
        batch_id = (batch_id or "").strip()
        if not batch_id:
            return "", "_Укажите batch_id._", [], gr.Dropdown()
        try:
            result = client.cancel_batch(batch_id)
        except ApiError as exc:
            return batch_id, f"❌ {exc}", [], gr.Dropdown()
        batch_id, markdown, rows, dropdown = _refresh_batch(batch_id)
        return (
            batch_id,
            f"🚫 Отменено элементов: {result.get('cancelled', 0)}\n\n{markdown}",
            rows,
            dropdown,
        )

    # -- pipelines tab handler ---------------------------------------------------

    def _refresh_pipelines() -> str:
        """``GET /pipelines`` → the registry tree Markdown."""
        try:
            payload = client.pipelines()
        except ApiError as exc:
            return f"❌ {exc}"
        return render_pipelines(payload)

    # -- layout ------------------------------------------------------------------

    with gr.Blocks(title="Loom Studio — воспроизводимый анализ", css=_VSCODE_CSS) as demo:
        state = gr.State(_new_state())

        with gr.Row(elem_classes="loom-workspace"):
            with gr.Column(scale=0, min_width=56, elem_classes="loom-activitybar"):
                activity = gr.Radio(
                    choices=[
                        ("🗂", "session"),
                        ("📦", "batch"),
                        ("🕘", "history"),
                        ("🧬", "pipelines"),
                    ],
                    value="session",
                    show_label=False,
                    container=False,
                    elem_classes="loom-activity-icons",
                )

            with gr.Sidebar(open=True, width=360, elem_classes="loom-sidebar"):
                with gr.Group(visible=True, elem_classes="loom-panel") as session_panel:
                    gr.Markdown("### 🗂 Сессия")
                    task_box = gr.Textbox(
                        label="Задача (текст или analysis.yaml)",
                        lines=4,
                        placeholder="Опишите анализ…",
                    )
                    provider_dd = gr.Dropdown(
                        label="LLM-провайдер", choices=list(_PROVIDER_CHOICES), value=None
                    )
                    _api_key_box = gr.Textbox(
                        label="API-ключ (не сохраняется)", type="password", placeholder="sk-…"
                    )
                    gr.Markdown(
                        "_Провайдер и ключ задаются на сервере через переменные окружения "
                        "(`LOOM_LLM`, `OPENAI_API_KEY`, …). Поля показаны для наглядности и "
                        "пока не передаются в API (ограничение MVP)._"
                    )
                    with gr.Row():
                        send_btn = gr.Button("▶ Запустить", variant="primary")
                        refresh_btn = gr.Button("⟳ Обновить")
                    session_id_box = gr.Textbox(label="Session ID", interactive=False)
                    stages_md = gr.Markdown()
                    with gr.Accordion("HITL: ожидает утверждения", open=False) as hitl_acc:
                        hitl_md = gr.Markdown()
                        choice_dd = gr.Dropdown(label="Выбор пайплайна", choices=[], visible=False)
                        comment_box = gr.Textbox(label="Комментарий (для отклонения)", lines=2)
                        with gr.Row():
                            approve_btn = gr.Button("Утвердить", variant="primary")
                            reject_btn = gr.Button("Отклонить", variant="stop")
                    sessions_dd = gr.Dropdown(label="Сессии (выберите, чтобы открыть)", choices=[])

                with gr.Group(visible=False, elem_classes="loom-panel") as batch_panel:
                    gr.Markdown("### 📦 Batch")
                    yamls_box = gr.Textbox(
                        label="analysis.yaml (несколько, разделитель `---`)", lines=8
                    )
                    with gr.Row():
                        create_batch_btn = gr.Button("Создать", variant="primary")
                        refresh_batch_btn = gr.Button("Обновить")
                        cancel_batch_btn = gr.Button("Отменить", variant="stop")
                    batch_id_box = gr.Textbox(label="Batch ID")
                    batch_md = gr.Markdown()
                    items_df = gr.Dataframe(
                        headers=["session_id", "status", ""],
                        datatype=["str", "str", "str"],
                        interactive=False,
                    )
                    batch_session_dd = gr.Dropdown(label="Drill-down: сессия batch'а", choices=[])

                with gr.Group(visible=False, elem_classes="loom-panel") as history_panel:
                    gr.Markdown("### 🕘 История")
                    history_search = gr.Textbox(label="Поиск по session_id", placeholder="sess…")
                    history_md = gr.Markdown("_Сессий пока нет._")
                    manual_session_box = gr.Textbox(label="Session ID вручную")
                    open_btn = gr.Button("Открыть сессию")

                with gr.Group(visible=False, elem_classes="loom-panel") as pipelines_panel:
                    gr.Markdown("### 🧬 Пайплайны")
                    pipelines_btn = gr.Button("⟳ Обновить реестр")
                    pipelines_md = gr.Markdown("_Нажмите «Обновить реестр»._")

            with gr.Column(scale=4, elem_classes="loom-main"), gr.Tabs():
                with gr.Tab("Граф"):
                    graph_plot = gr.Plot(label="Граф агента")
                with gr.Tab("Отчёт"):
                    report_md = gr.Markdown()
                with gr.Tab("Вердикт"):
                    verdict_md = gr.Markdown()
                with gr.Tab("Стоимость"):
                    cost_md = gr.Markdown()
                with gr.Tab("Лог"):
                    chat = gr.Chatbot(label="Чат / журнал сессии", type="messages", height=520)

        with gr.Accordion("События (живой журнал)", open=True, elem_classes="loom-bottom"):
            log_filter = gr.CheckboxGroup(
                choices=[
                    ("этапы", "stage"),
                    ("агент", "agent"),
                    ("HITL", "hitl"),
                    ("ошибки", "error"),
                ],
                value=list(_LOG_FILTER_ALL),
                label="Фильтр событий",
            )
            log_md = gr.Markdown(elem_classes="loom-log")

        status_bar = gr.HTML(render_status_bar(_new_state()), elem_classes="loom-statusbar-host")

        session_outputs = [
            chat,
            state,
            session_id_box,
            stages_md,
            hitl_acc,
            hitl_md,
            choice_dd,
            verdict_md,
            report_md,
            cost_md,
            sessions_dd,
            history_md,
            graph_plot,
            status_bar,
            log_md,
        ]
        batch_outputs = [batch_id_box, batch_md, items_df, batch_session_dd]

        # -- wiring ---------------------------------------------------------------

        activity.change(
            _toggle_panels, [activity], [session_panel, batch_panel, history_panel, pipelines_panel]
        )
        provider_dd.change(_set_provider, [provider_dd, state], [state, status_bar])
        log_filter.change(_filter_log, [log_filter, state], [state, log_md])
        pipelines_btn.click(_refresh_pipelines, None, [pipelines_md])

        clear_task = _clear_task
        send_btn.click(_send, [task_box, chat, state], session_outputs).then(
            clear_task, None, task_box
        )
        task_box.submit(_send, [task_box, chat, state], session_outputs).then(
            clear_task, None, task_box
        )
        refresh_btn.click(_pump, [chat, state], session_outputs)
        approve_btn.click(_approve, [choice_dd, chat, state], session_outputs)
        reject_btn.click(_reject, [comment_box, chat, state], session_outputs)

        sessions_dd.input(_open_session, [sessions_dd, chat, state], session_outputs)

        create_batch_btn.click(_create_batch, [yamls_box], batch_outputs)
        refresh_batch_btn.click(_refresh_batch, [batch_id_box], batch_outputs)
        cancel_batch_btn.click(_cancel_batch, [batch_id_box], batch_outputs)

        history_search.input(_filter_history, [history_search, state], [history_md])
        open_btn.click(_open_session, [manual_session_box, chat, state], session_outputs)
        batch_session_dd.input(_open_session, [batch_session_dd, chat, state], session_outputs)

    return demo


def _clear_task() -> str:
    """Clear the task textbox after a send (gradio ``.then`` chain)."""
    return ""


def _new_state() -> dict[str, Any]:
    """Initial UI state (session id, SSE cursor, pending card, panels, graph)."""
    return {
        "session_id": None,
        "last_seq": None,
        "pending": None,
        "verdict": None,
        "sessions": [],
        "stages_md": "",
        "verdict_md": "",
        "report_md": "",
        "cost_md": "",
        "events": [],
        "sse_connected": False,
        "provider": None,
        "cost": None,
        "log_filters": list(_LOG_FILTER_ALL),
    }


def run_demo(
    api_url: str | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 7860,
    share: bool = False,
    api_token: str | None = None,
) -> None:
    """Build and launch the demo (blocking; used by ``loom ui``).

    Args:
        api_url: API base URL; ``None`` → :func:`api_url_from_env`.
        host: Bind address for the Gradio server.
        port: Port for the Gradio server.
        share: Create a temporary public gradio.link.
        api_token: Bearer token for the API; ``None`` → ``LOOM_API_TOKEN``.

    Basic auth is enabled only when both ``LOOM_UI_USER`` and
    ``LOOM_UI_PASSWORD`` are configured (see :func:`ui_credentials_from_env`);
    without them the demo launches exactly as before.

    """
    demo = build_demo(api_url, api_token=api_token)
    launch_kwargs: dict[str, Any] = {
        "server_name": host,
        "server_port": port,
        "share": share,
        "show_error": True,
    }
    auth = ui_credentials_from_env()
    if auth is not None:
        launch_kwargs["auth"] = auth
    demo.launch(**launch_kwargs)


if __name__ == "__main__":
    run_demo()
