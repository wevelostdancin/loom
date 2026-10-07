"""Pure UI logic for the Gradio demo (WP8, plan §2 WP8).

Everything here is a pure function over plain dicts/strings — no gradio, no
I/O, no ``loom.*`` imports — so it is unit-testable without the ``web``
extra installed. The Gradio shell ([web/gradio_demo.py](gradio_demo.py))
stays thin: it fetches data through [web/api_client.py](api_client.py) and
delegates all mapping/formatting to this module.

Covered mappings (plan §2 WP8 component table):

- SSE parsing: ``GET /sessions/{id}/events`` chunks → :class:`SseEvent`
  (``event: kind``, ``id: seq``, JSON ``data``; keep-alive comments ignored).
- Stage panel: ``stage``/``agent_step`` events → the
  select → plan → params → run → interpret checklist.
- HITL cards: ``GET .../pending`` payload → :class:`HitlCard`
  (``pipeline_choice`` with top-3 / ``plan`` / ``params`` / ``conclusion``,
  tech-spec §4) plus the ``approve``/``reject`` request payloads.
- Verdict card: verdict + report Markdown (metrics vs thresholds,
  interventions, RO-Crate artifact, §12/§14.2) + cost aggregate (WP6).
- Batch dashboard: ``GET /batch/{id}`` + ``GET /batch/{id}/items`` →
  status aggregation (§9.1).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

__all__ = [
    "HitlCard",
    "SseEvent",
    "SseParser",
    "approve_payload",
    "batch_dashboard",
    "batch_items_rows",
    "cost_markdown",
    "event_to_chat_line",
    "extract_artifact_key",
    "history_markdown",
    "parse_sse_text",
    "pending_to_card",
    "reject_payload",
    "stage_panel",
    "status_emoji",
    "verdict_card",
    "verdict_from_report",
]

# ---------------------------------------------------------------------------
# Verdicts (WP5, §12)
# ---------------------------------------------------------------------------

#: Verdict value → human label with an at-a-glance marker.
VERDICT_LABELS: dict[str, str] = {
    "reproduced": "✅ Воспроизведено",
    "reproduced_with_interventions": "✅ Воспроизведено (с вмешательствами)",
    "requires_human_confirmation": "⚠️ Требует подтверждения человеком",
    "not_reproduced_explained": "❌ Не воспроизведено (объяснено)",
    "not_reproduced_unexplained": "❌ Не воспроизведено (без объяснения)",
}

#: Lifecycle status → emoji (§11 statuses; batch dashboard §9.1).
_STATUS_EMOJI: dict[str, str] = {
    "pending": "⏳",
    "running": "▶️",
    "waiting_hitl": "⏸",
    "done": "✅",
    "failed": "❌",
    "cancelled": "🚫",
}

#: Graph stages in execution order (tech-spec §4 graph; plan §2 WP8 panel).
_STAGE_ORDER: tuple[str, ...] = (
    "select_pipeline",
    "plan",
    "prepare_params",
    "run_pipeline",
    "interpret",
)

#: Node name → panel label.
_STAGE_LABELS: dict[str, str] = {
    "select_pipeline": "Выбор пайплайна",
    "plan": "План",
    "prepare_params": "Параметры",
    "run_pipeline": "Запуск пайплайна",
    "interpret": "Интерпретация",
}

#: HITL type → card title (tech-spec §4).
_HITL_TITLES: dict[str, str] = {
    "pipeline_choice": "Выбор пайплайна",
    "plan": "Утверждение плана",
    "params": "Утверждение параметров",
    "conclusion": "Утверждение вывода",
}

_ARTIFACT_LINE_RE = r"^-\s*`{kind}`:\s*`([^`]+)`\s*$"
_VERDICT_LINE_RE = r"^##\s*Verdict\s*$\n^\*\*([a-z_]+)\*\*"


# ---------------------------------------------------------------------------
# SSE parsing (WP3, §8)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SseEvent:
    """One decoded SSE event (§8 wire format).

    Attributes:
        seq: The ``id:`` field (monotonic per-session sequence); ``None``
            when absent or non-numeric.
        kind: The ``event:`` field (one of ``loom.server.events.EVENT_KINDS``);
            ``"message"`` per the SSE spec when the line is missing.
        data: Decoded JSON payload; ``{"raw": <text>}`` when the payload is
            not a JSON object.

    """

    seq: int | None
    kind: str
    data: dict[str, Any]


class SseParser:
    """Incremental SSE parser: feed network chunks, get decoded events.

    The parser is stateful across ``feed`` calls (an event block may be split
    between chunks) but performs no I/O — pure text transformation.

    Examples:
        >>> parser = SseParser()
        >>> parser.feed('id: 1\\nevent: stage\\ndata: {"node": "plan"}\\n\\n')
        [SseEvent(seq=1, kind='stage', data={'node': 'plan'})]
        >>> parser.feed(": keep-alive\\n\\n")  # comments are ignored
        []

    """

    def __init__(self) -> None:
        self._buffer: str = ""

    def feed(self, chunk: str) -> list[SseEvent]:
        """Append a chunk and return every complete event it completed.

        Args:
            chunk: Raw text chunk from the SSE stream (may contain partial
                blocks, several blocks, or only comments).

        Returns:
            Events decoded from the buffer, in stream order.

        """
        self._buffer += chunk
        events: list[SseEvent] = []
        while "\n\n" in self._buffer:
            block, self._buffer = self._buffer.split("\n\n", 1)
            event = _parse_sse_block(block)
            if event is not None:
                events.append(event)
        return events


def parse_sse_text(text: str) -> list[SseEvent]:
    """Parse a complete SSE transcript in one call (``SseParser`` shortcut)."""
    parser = SseParser()
    return parser.feed(text)


def _parse_sse_block(block: str) -> SseEvent | None:
    """Decode one SSE block (fields up to the blank line); ``None`` if empty."""
    seq: int | None = None
    kind = "message"
    data_lines: list[str] = []
    for line in block.split("\n"):
        if not line or line.startswith(":"):
            continue  # keep-alive comment (§8) or empty field line
        if line.startswith("id:"):
            try:
                seq = int(line[3:].strip())
            except ValueError:
                seq = None
        elif line.startswith("event:"):
            kind = line[6:].strip() or "message"
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    if not data_lines:
        return None
    data_text = "\n".join(data_lines)
    try:
        decoded: Any = json.loads(data_text)
    except json.JSONDecodeError:
        return SseEvent(seq=seq, kind=kind, data={"raw": data_text})
    if not isinstance(decoded, dict):
        return SseEvent(seq=seq, kind=kind, data={"raw": decoded})
    return SseEvent(seq=seq, kind=kind, data=decoded)


# ---------------------------------------------------------------------------
# Stage panel (plan §2 WP8: select → plan → params → run → verdict)
# ---------------------------------------------------------------------------


def stage_panel(events: Iterable[SseEvent]) -> str:
    """Render the stage checklist from ``stage``/``agent_step`` events.

    Args:
        events: Decoded SSE events in stream order.

    Returns:
        Markdown: every known stage marked ✅ (finished), the last seen one
        ⏳ (current), unseen ones ·; ``verdict``/``error`` events add a
        terminal line. Empty-state hint when no stage events exist.

    """
    seen: list[str] = []
    has_verdict = False
    has_error = False
    for event in events:
        if event.kind in {"stage", "agent_step"}:
            node = str(event.data.get("node") or "")
            if node and node not in seen:
                seen.append(node)
        elif event.kind == "verdict":
            has_verdict = True
        elif event.kind == "error":
            has_error = True
    if not seen:
        return "_Этапы появятся после запуска задачи._"
    ordered = [node for node in _STAGE_ORDER if node in seen]
    ordered += [node for node in seen if node not in _STAGE_ORDER]
    lines = ["**Этапы**", ""]
    for index, node in enumerate(ordered):
        mark = "✅" if index < len(ordered) - 1 else "⏳"
        label = _STAGE_LABELS.get(node, node)
        lines.append(f"- {mark} {label} (`{node}`)")
    if has_verdict:
        lines.append("- 🏁 Вердикт сформирован")
    if has_error:
        lines.append("- ❌ Ошибка выполнения")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# HITL cards (tech-spec §4)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HitlCard:
    """What the UI shows for one pending HITL point (§4).

    Attributes:
        hitl_type: ``pipeline_choice`` / ``plan`` / ``params`` / ``conclusion``.
        title: Human card title.
        body_markdown: Card body (content of what is being approved).
        choices: Candidate pipelines for ``pipeline_choice`` (top-3, §7);
            empty for the other types.

    """

    hitl_type: str
    title: str
    body_markdown: str
    choices: tuple[str, ...] = ()


def pending_to_card(pending: Mapping[str, Any] | None) -> HitlCard | None:
    """Map a ``GET .../pending`` payload to a card; ``None`` when nothing pending.

    Args:
        pending: The ``pending`` object from the API (``{type, content,
            created_at, ...}`` with ``content`` already parsed by the
            endpoint) or ``None``.

    Returns:
        :class:`HitlCard` for a known/unknown type, ``None`` when ``pending``
        is ``None`` or has no ``type``.

    """
    if not pending:
        return None
    hitl_type = str(pending.get("type") or "")
    if not hitl_type:
        return None
    content = pending.get("content")
    title = _HITL_TITLES.get(hitl_type, f"Утверждение: {hitl_type}")
    if hitl_type == "pipeline_choice":
        candidates = [str(c) for c in (content or {}).get("candidates") or []]
        task = (content or {}).get("task") or ""
        body_lines = ["Уверенность selector'а ниже порога — выберите пайплайн:", ""]
        body_lines += [f"{index}. `{name}`" for index, name in enumerate(candidates, start=1)]
        if task:
            body_lines += ["", f"> Задача: {task}"]
        return HitlCard(
            hitl_type=hitl_type,
            title=title,
            body_markdown="\n".join(body_lines),
            choices=tuple(candidates),
        )
    return HitlCard(hitl_type=hitl_type, title=title, body_markdown=_content_markdown(content))


def _content_markdown(content: Any) -> str:
    """Render pending content as Markdown (text as-is, dict as a JSON block)."""
    if content is None:
        return "_нет содержимого_"
    if isinstance(content, str):
        return content
    return "```json\n" + json.dumps(content, ensure_ascii=False, indent=2) + "\n```"


def approve_payload(card: HitlCard, choice: str | None = None) -> dict[str, Any]:
    """Build the ``POST .../approve`` body for a card (§4).

    Args:
        card: The card being approved.
        choice: Human's pipeline choice; used only for ``pipeline_choice``
            (defaults to the first candidate).

    Returns:
        ``{"type": ..., "content": ...}`` — for ``pipeline_choice`` the
        content fixes the choice (``{"pipeline": <name>}``), otherwise the
        content is empty (the graph resumes as-is).

    """
    if card.hitl_type == "pipeline_choice":
        selected = choice or (card.choices[0] if card.choices else "")
        return {"type": card.hitl_type, "content": {"pipeline": selected}}
    return {"type": card.hitl_type, "content": {}}


def reject_payload(card: HitlCard, comment: str) -> dict[str, Any]:
    """Build the ``POST .../reject`` body for a card (§4: comment → HumanMessage)."""
    return {"type": card.hitl_type, "comment": comment}


# ---------------------------------------------------------------------------
# Chat lines from events
# ---------------------------------------------------------------------------


def event_to_chat_line(event: SseEvent) -> str | None:
    """Map one SSE event to a chat message; ``None`` for noisy kinds.

    ``pipeline_progress`` (per-process Nextflow trace deltas, §8) is too
    chatty for the chat and is surfaced via the stage panel instead.
    """
    kind = event.kind
    if kind in {"stage", "agent_step"}:
        icon = "🧠" if kind == "agent_step" else "🔧"
        return f"{icon} этап `{event.data.get('node', '?')}`"
    if kind == "hitl_pending":
        return f"⏸ Ожидается утверждение: **{event.data.get('type', '?')}**"
    if kind == "verdict":
        verdict = str(event.data.get("verdict", "?"))
        return f"🏁 Вердикт: **{VERDICT_LABELS.get(verdict, verdict)}**"
    if kind == "intervention":
        return "🩹 Зарегистрировано вмешательство self-healing (§2.6)"
    if kind == "error":
        detail = event.data.get("error") or event.data.get("exit_code") or "?"
        return f"❌ Ошибка: {detail}"
    if kind == "done":
        return f"✅ Сессия завершена ({event.data.get('status', 'done')})"
    return None


# ---------------------------------------------------------------------------
# Verdict card (WP5 §12/§14.2 + WP6 cost)
# ---------------------------------------------------------------------------


def verdict_card(
    verdict: str | None,
    report_markdown: str | None,
    cost: Mapping[str, Any] | None,
) -> str:
    """Render the verdict card: verdict + report + RO-Crate link + cost.

    Args:
        verdict: Verdict value from the ``verdict`` event (§12) or parsed
            from the report; ``None`` when unknown.
        report_markdown: ``GET .../report`` body (already contains metrics
            vs thresholds, interventions, artifacts); ``None`` → honest
            "not generated yet" note (the API 404s, no fake success).
        cost: ``GET .../cost`` aggregate or ``None``.

    Returns:
        Markdown for the verdict card.

    """
    lines: list[str] = []
    if verdict is not None:
        lines += [f"## Вердикт: {VERDICT_LABELS.get(verdict, verdict)}", ""]
    if report_markdown:
        crate_key = extract_artifact_key(report_markdown, "ro_crate")
        if crate_key:
            lines += [f"**RO-Crate:** `{crate_key}`", ""]
        lines += [report_markdown, ""]
    else:
        lines += ["_Отчёт ещё не сформирован (сессия без вердикта)._"]
    if cost is not None:
        lines += ["", cost_markdown(cost)]
    return "\n".join(lines).strip() + "\n"


def extract_artifact_key(report_markdown: str, kind: str = "ro_crate") -> str | None:
    """Extract an artifact key from the report's ``## Artifacts`` list.

    Report lines look like ``- ``kind``: ``key``` (§14.2); the RO-Crate key
    is the crate reference shown on the verdict card.
    """
    match = re.search(_ARTIFACT_LINE_RE.format(kind=re.escape(kind)), report_markdown, re.MULTILINE)
    return match.group(1) if match else None


def verdict_from_report(report_markdown: str) -> str | None:
    """Parse the verdict value from the report's ``## Verdict`` heading."""
    match = re.search(_VERDICT_LINE_RE, report_markdown, re.MULTILINE)
    return match.group(1) if match else None


def cost_markdown(cost: Mapping[str, Any]) -> str:
    """Render the ``GET .../cost`` aggregate (WP6) as a Markdown table."""
    lines = ["## Стоимость", ""]
    providers = cost.get("by_provider") or []
    if providers:
        lines += [
            "| Провайдер | input tok | output tok | вызовы |",
            "|---|---|---|---|",
        ]
        for provider in providers:
            lines.append(
                "| {name} | {inp} | {out} | {calls} |".format(
                    name=provider.get("llm_provider", "?"),
                    inp=provider.get("input_tokens", 0),
                    out=provider.get("output_tokens", 0),
                    calls=provider.get("calls", 0),
                )
            )
    total_usd = float(cost.get("total_cost_usd") or 0.0)
    total_compute = float(cost.get("total_compute_seconds") or 0.0)
    lines += ["", f"**Итого:** ${total_usd:.4f} · compute: {total_compute:.1f} s"]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Batch dashboard (WP7, §9.1)
# ---------------------------------------------------------------------------


def status_emoji(status: str) -> str:
    """Lifecycle status → emoji (unknown statuses get a neutral dot)."""
    return _STATUS_EMOJI.get(status, "•")


def batch_items_rows(items: Iterable[Mapping[str, Any]]) -> list[list[str]]:
    """Map ``GET /batch/{id}/items`` to ``[session_id, status, emoji]`` rows."""
    rows: list[list[str]] = []
    for item in items:
        session_id = str(item.get("session_id", ""))
        status = str(item.get("status", ""))
        rows.append([session_id, status, status_emoji(status)])
    return rows


def batch_dashboard(
    status: Mapping[str, Any] | None,
    items: Iterable[Mapping[str, Any]] | None,
) -> str:
    """Aggregate ``GET /batch/{id}`` + ``GET /batch/{id}/items`` into Markdown.

    Args:
        status: The batch aggregate (``{batch_id, total, counts}``) or
            ``None`` for an unknown batch (404).
        items: The batch elements or ``None``.

    Returns:
        Markdown: counts per status + a per-session table (drill-down ids).

    """
    if status is None:
        return "_Batch не найден._"
    counts = status.get("counts") or {}
    total = status.get("total", 0)
    parts = [f"{status_emoji(key)} {key}: {value}" for key, value in sorted(counts.items())]
    summary = f"**Всего:** {total}" + (f" · {' · '.join(parts)}" if parts else "")
    lines = [f"## Batch `{status.get('batch_id', '')}`", "", summary, ""]
    rows = batch_items_rows(items or [])
    if rows:
        lines += ["| session | статус |", "|---|---|"]
        lines += [
            f"| `{session_id}` | {emoji} {status_name} |" for session_id, status_name, emoji in rows
        ]
    else:
        lines.append("_Элементов нет._")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Session history (plan §2 WP8: «История сессий»)
# ---------------------------------------------------------------------------


def history_markdown(session_ids: Iterable[str]) -> str:
    """Render the sessions opened in this browser session as a Markdown list."""
    ids = list(session_ids)
    if not ids:
        return "_Сессий пока нет — отправьте задачу во вкладке «Сессия»._"
    return "\n".join(f"- `{session_id}`" for session_id in ids)
