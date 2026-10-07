"""Gradio demo for Loom (WP8, plan §2 WP8).

A thin shell over the HTTP API (tech-spec §9.3): the UI never imports the
loom core — all state comes from ``loom/server/api.py`` through
[web/api_client.py](api_client.py). Pure UI logic (SSE parsing, HITL cards,
verdict formatting, batch aggregation) lives in
[web/ui_logic.py](ui_logic.py) and is tested without gradio.

Tabs (plan §2 WP8 component table):

- **Сессия** — chat (task text or analysis.yaml) + stage panel + HITL
  cards (approve/reject, §4) + verdict card (report, RO-Crate, cost).
- **Batch** — create a batch from several analysis.yaml payloads, status
  aggregation, drill-down into a session, cancel (§9.1).
- **История** — reopen a session by id (report/verdict/cost).

Run: ``loom ui`` or ``python web/gradio_demo.py`` (requires
``pip install 'loom[web]'``). API base URL: ``LOOM_API_URL`` env var or the
``--api-url`` CLI option (default ``http://127.0.0.1:8000``).
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:  # direct `python web/gradio_demo.py` run
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gradio as gr
import yaml

from web.api_client import ApiError, LoomApiClient, api_url_from_env
from web.ui_logic import (
    HitlCard,
    SseEvent,
    SseParser,
    approve_payload,
    batch_dashboard,
    batch_items_rows,
    event_to_chat_line,
    pending_to_card,
    reject_payload,
    stage_panel,
    verdict_card,
    verdict_from_report,
)

__all__ = ["build_demo", "run_demo"]

#: Separator between several analysis.yaml payloads in the batch textbox.
_YAML_SEPARATOR_RE = re.compile(r"^\s*---\s*$", re.MULTILINE)

#: Chat message roles (gradio ≥5 ``type="messages"`` chatbot format).
_USER = "user"
_ASSISTANT = "assistant"

#: Output tuple order shared by every session-tab handler.
# chat, state, session_id_box, stages_md, hitl_acc, hitl_md, choice_dd,
# verdict_md, report_md, history_dd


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


def build_demo(api_url: str | None = None) -> gr.Blocks:
    """Build the Gradio Blocks application (no launch).

    Args:
        api_url: API base URL; ``None`` → :func:`api_url_from_env`.

    Returns:
        The assembled ``gr.Blocks`` demo (call ``.launch()`` to serve it).

    """
    client = LoomApiClient(api_url or api_url_from_env())

    # -- shared helpers --------------------------------------------------------

    def _outputs(
        history: list[dict[str, str]],
        state: dict[str, Any],
        *,
        stages: str | None = None,
        hitl_card: HitlCard | None = None,
        verdict: str | None = None,
        report: str | None = None,
    ) -> tuple[Any, ...]:
        """Assemble the session-tab output tuple, caching rendered panels in state."""
        if stages is not None:
            state["stages_md"] = stages
        if verdict is not None:
            state["verdict_md"] = verdict
        if report is not None:
            state["report_md"] = report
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
        return (
            history,
            state,
            state.get("session_id") or "",
            state.get("stages_md") or "_Этапы появятся после запуска задачи._",
            acc_update,
            hitl_md,
            choice_update,
            state.get("verdict_md") or "",
            state.get("report_md") or "",
            gr.update(choices=list(state.get("sessions") or [])),
        )

    def _fetch_verdict(session_id: str, state: dict[str, Any]) -> tuple[str, str]:
        """Load report + cost and render the verdict card (WP5/WP6)."""
        try:
            report_md: str | None = client.report(session_id)
            cost: dict[str, Any] | None = client.cost(session_id)
        except ApiError as exc:
            return f"⚠️ Не удалось загрузить отчёт/стоимость: {exc}", ""
        verdict = state.get("verdict") or (verdict_from_report(report_md) if report_md else None)
        return verdict_card(verdict, report_md, cost), report_md or ""

    def _pump(history: list[dict[str, str]], state: dict[str, Any]) -> Iterator[tuple[Any, ...]]:
        """Stream session events into the UI until a pause or terminal status.

        A pending HITL point blocks the stream (§4): the card is shown and
        the pump returns; approve/reject re-enter the pump. On ``done`` the
        verdict card (report + cost) is fetched and the stream ends.
        """
        session_id = state.get("session_id")
        if not session_id:
            yield _outputs(history, state, stages="_Сессия не создана._")
            return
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
        events: list[SseEvent] = []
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
                        verdict_md, report_md = _fetch_verdict(session_id, state)
                        yield _outputs(
                            history,
                            state,
                            stages=stage_panel(events),
                            verdict=verdict_md,
                            report=report_md,
                        )
                        return  # verdict fetched once; skip the terminal refresh (T7.4b)
        except ApiError as exc:
            history.append({"role": _ASSISTANT, "content": f"❌ {exc}"})
        # Terminal refresh: after the stream ends, fetch the final verdict card.
        verdict_md, report_md = _fetch_verdict(session_id, state)
        yield _outputs(
            history, state, stages=stage_panel(events), verdict=verdict_md, report=report_md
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
        state.setdefault("last_seq", None)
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
            # Honest UX: text-only submission needs the selector (WP1) and the
            # API answers 422 until then — surface the message as-is.
            try:
                client.submit_task(session_id, task_text=text)
            except ApiError as exc:
                history.append(
                    {
                        "role": _ASSISTANT,
                        "content": (
                            f"❌ {exc}\n\nПока вставьте analysis.yaml с явным "
                            "`pipeline:` — выбор пайплайна по тексту (selector) не подключён."
                        ),
                    }
                )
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
                "sessions": list(state.get("sessions") or []),
            }
        )
        if session_id not in state["sessions"]:
            state["sessions"] = [*state["sessions"], session_id]
        history.append({"role": _ASSISTANT, "content": f"📂 Открыта сессия `{session_id}`"})
        yield _outputs(history, state)
        yield from _pump(history, state)

    # -- batch tab handlers (§9.1) ---------------------------------------------

    def _create_batch(yamls_text: str) -> tuple[str, str, list[list[str]], gr.Dropdown]:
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

    def _refresh_batch(batch_id: str) -> tuple[str, str, list[list[str]], gr.Dropdown]:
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

    def _cancel_batch(batch_id: str) -> tuple[str, str, list[list[str]], gr.Dropdown]:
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

    # -- layout ------------------------------------------------------------------

    with gr.Blocks(title="Loom — воспроизводимый анализ") as demo:
        gr.Markdown(
            "# Loom — воспроизводимый анализ с аудитом\n"
            "Формулируйте задачу, утверждайте план и параметры, получайте отчёт "
            "(WP8, plan §2 WP8). Демо общается только с HTTP API."
        )
        state = gr.State(_new_state())

        with gr.Tab("Сессия"):
            chat = gr.Chatbot(label="Чат", type="messages", height=420)
            task_box = gr.Textbox(
                label="Задача (текст или analysis.yaml)", lines=4, placeholder="Опишите анализ…"
            )
            with gr.Row():
                send_btn = gr.Button("Отправить", variant="primary")
                refresh_btn = gr.Button("Обновить")
            session_id_box = gr.Textbox(label="Session ID", interactive=False)
            stages_md = gr.Markdown()
            with gr.Accordion("HITL: ожидает утверждения", open=False, visible=True) as hitl_acc:
                hitl_md = gr.Markdown()
                choice_dd = gr.Dropdown(label="Выбор пайплайна", choices=[], visible=False)
                comment_box = gr.Textbox(label="Комментарий (для отклонения)", lines=2)
                with gr.Row():
                    approve_btn = gr.Button("Утвердить", variant="primary")
                    reject_btn = gr.Button("Отклонить", variant="stop")
            verdict_md = gr.Markdown()
            report_md = gr.Markdown()

        with gr.Tab("Batch"):
            yamls_box = gr.Textbox(label="analysis.yaml (несколько, разделитель `---`)", lines=10)
            with gr.Row():
                create_batch_btn = gr.Button("Создать batch", variant="primary")
                refresh_batch_btn = gr.Button("Обновить")
                cancel_batch_btn = gr.Button("Отменить незавершённые", variant="stop")
            batch_id_box = gr.Textbox(label="Batch ID")
            batch_md = gr.Markdown()
            items_df = gr.Dataframe(
                headers=["session_id", "status", ""],
                datatype=["str", "str", "str"],
                interactive=False,
            )
            batch_session_dd = gr.Dropdown(label="Drill-down: сессия batch'а", choices=[])

        with gr.Tab("История"):
            gr.Markdown("Сессии, открытые в этом браузере, плюс ручной ввод session_id.")
            history_dd = gr.Dropdown(label="Сессии", choices=[])
            manual_session_box = gr.Textbox(label="Session ID вручную")
            open_btn = gr.Button("Открыть сессию")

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
            history_dd,
        ]
        batch_outputs = [batch_id_box, batch_md, items_df, batch_session_dd]

        # -- wiring ---------------------------------------------------------------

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

        create_batch_btn.click(_create_batch, [yamls_box], batch_outputs)
        refresh_batch_btn.click(_refresh_batch, [batch_id_box], batch_outputs)
        cancel_batch_btn.click(_cancel_batch, [batch_id_box], batch_outputs)

        open_btn.click(_open_session, [manual_session_box, chat, state], session_outputs)
        history_dd.input(_open_session, [history_dd, chat, state], session_outputs)
        batch_session_dd.input(_open_session, [batch_session_dd, chat, state], session_outputs)

    return demo


def _clear_task() -> str:
    """Clear the task textbox after a send (gradio ``.then`` chain)."""
    return ""


def _new_state() -> dict[str, Any]:
    """Initial UI state (session id, SSE cursor, pending card, rendered panels)."""
    return {
        "session_id": None,
        "last_seq": None,
        "pending": None,
        "verdict": None,
        "sessions": [],
        "stages_md": "",
        "verdict_md": "",
        "report_md": "",
    }


def run_demo(
    api_url: str | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 7860,
    share: bool = False,
) -> None:
    """Build and launch the demo (blocking; used by ``loom ui``).

    Args:
        api_url: API base URL; ``None`` → :func:`api_url_from_env`.
        host: Bind address for the Gradio server.
        port: Port for the Gradio server.
        share: Create a temporary public gradio.link.

    """
    demo = build_demo(api_url)
    demo.launch(server_name=host, server_port=port, share=share, show_error=True)


if __name__ == "__main__":
    run_demo()
