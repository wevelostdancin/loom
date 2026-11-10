"""Research State: the scientific frame a session's prompt carries (spec §8).

Compaction keeps what fits: paths, ids, the last few numbers. The frame of the
work — what is being tested, which hypotheses still stand, what was already
rejected and why, which files are the canonical data — is exactly what a summary
drops first and what the next turn needs most. This module renders that frame
from durable facts (the goal state, the corpus) and from the workspace listing,
and hashes it so the prompt stays byte-identical while nothing scientific
changed: an unchanged block keeps the provider's prompt cache warm, a changed
one is worth the cache miss.

Everything here is best-effort. A store that cannot answer, a corrupt fact or a
workspace that vanished yields an empty block instead of breaking the turn: the
research state is an aid to the agent, never a precondition of it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from loom.corpus.models import CorpusEntity
from loom.corpus.store import SqliteCorpusStore
from loom.server.store import SessionStore

__all__ = ["render_research_state", "research_state_fingerprint"]

#: Extensions of a canonical dataset: files the analyses read, never bulk logs.
DATASET_SUFFIXES = frozenset({".h5ad", ".tsv", ".csv", ".parquet", ".vcf"})

#: How deep under the workspace the dataset scan goes (root files included).
MAX_DATASET_DEPTH = 2

#: Section quotas: the block is a reminder, not the corpus dump.
MAX_DATASETS = 20
MAX_SIGNALS = 8
MAX_REJECTED = 8
MAX_CHECKPOINTS = 3
MAX_HYPOTHESIS_CHARS = 300
MAX_GOAL_CHARS = 500

#: Directories that never hold the session's canonical data and can be huge.
SKIPPED_DIRS = frozenset({"node_modules", "__pycache__"})

#: Words that mark a note as a confounder, a failure or a negative result.
SIGNAL_WORDS = ("fail", "confound", "batch", "negative")

#: Statuses that are a closed path rather than a live question.
REJECTED_STATUSES = frozenset({"refuted", "rejected"})


def _clip(text: object, limit: int) -> str:
    """One line of at most limit characters, ellipsis when cut."""
    value = " ".join(str(text).split())
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


def _count(value: object) -> int:
    """A positive int, or 0 for anything else (a corrupt fact must not raise)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _criteria(value: object) -> list[str]:
    """Success criteria as a list of lines; one string is one criterion."""
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _checkpoint_text(item: object) -> str:
    """The line a checkpoint entry says, whatever shape the writer chose.

    T2 writes {"at", "note", "actor"}; older goals carry plain strings, and a
    hand-written fact may use another key, so the first readable one wins.
    """
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, Mapping):
        for key in ("note", "summary", "text", "detail", "what", "checkpoint"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _checkpoints(value: object) -> list[str]:
    """The last MAX_CHECKPOINTS checkpoint lines, oldest first."""
    if not isinstance(value, (list, tuple)):
        return []
    lines = [text for item in value if (text := _checkpoint_text(item))]
    return lines[-MAX_CHECKPOINTS:]


def _goal_view(store: SessionStore, session_id: str) -> dict[str, Any] | None:
    """The active goal as the block shows it, or None when there is none."""
    goal = store.get_fact(session_id, "goal_state")
    if not isinstance(goal, Mapping):
        return None
    objective = str(goal.get("objective") or "").strip()
    if not objective:
        return None
    return {
        "objective": _clip(objective, MAX_GOAL_CHARS),
        "phase": str(goal.get("phase") or ""),
        "rounds": _count(goal.get("rounds")),
        "max_rounds": _count(goal.get("max_rounds")),
        "criteria": _criteria(goal.get("criteria")),
        "checkpoints": _checkpoints(goal.get("checkpoints")),
    }


def _hypothesis_view(entity: CorpusEntity) -> dict[str, Any]:
    """One hypothesis as data: id, statement, status, evidence, statistics."""
    payload = entity.payload
    raw_links = payload.get("links")
    evidence = [str(item) for item in raw_links] if isinstance(raw_links, (list, tuple)) else []
    raw_statistics = payload.get("statistics")
    return {
        "id": entity.id,
        "text": _clip(payload.get("text") or "", MAX_HYPOTHESIS_CHARS),
        "status": str(payload.get("status") or "open"),
        "evidence": evidence,
        "statistics": dict(raw_statistics) if isinstance(raw_statistics, Mapping) else None,
        "note": str(payload.get("note") or "").strip(),
    }


def _signals(entities: Sequence[CorpusEntity]) -> list[str]:
    """Notes and claims that name a confounder or a negative result, capped."""
    lines: list[str] = []
    for entity in entities:
        if entity.kind not in ("experiment_note", "claim"):
            continue
        text = str(entity.payload.get("text") or "")
        lowered = text.lower()
        if not any(word in lowered for word in SIGNAL_WORDS):
            continue
        lines.append(f"[{entity.kind}] {_clip(text, 240)}")
        if len(lines) >= MAX_SIGNALS:
            break
    return lines


def _human_size(size: int) -> str:
    """Bytes as a short label: the order of magnitude is what the agent needs."""
    value = float(size)
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _datasets(workspace: str | Path) -> list[dict[str, Any]]:
    """Canonical data files under the workspace, by name and size only.

    The scan never opens a file: a dataset is often gigabytes, and the block
    only needs to point the agent at it. Hidden directories and the dependency
    trees are skipped, symlinks are not followed (a link out of the workspace is
    not the session's data), and the list is capped.
    """
    root = Path(workspace)
    found: list[tuple[str, int]] = []
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        directory, depth = stack.pop()
        try:
            entries = sorted(directory.iterdir(), key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    if (
                        depth < MAX_DATASET_DEPTH
                        and not entry.name.startswith(".")
                        and entry.name not in SKIPPED_DIRS
                    ):
                        stack.append((entry, depth + 1))
                elif entry.suffix.lower() in DATASET_SUFFIXES and entry.is_file():
                    found.append((entry.relative_to(root).as_posix(), entry.stat().st_size))
            except OSError:
                continue
    found.sort()
    return [{"path": path, "size": size} for path, size in found[:MAX_DATASETS]]


def _collect(store: SessionStore, session_id: str, workspace: str | Path | None) -> dict[str, Any]:
    """Everything the block shows, as plain data (render and hash share it)."""
    entities = SqliteCorpusStore(store).by_session(session_id)
    return {
        "goal": _goal_view(store, session_id),
        "hypotheses": [
            _hypothesis_view(entity) for entity in entities if entity.kind == "hypothesis"
        ],
        "signals": _signals(entities),
        "datasets": _datasets(workspace) if workspace is not None else [],
    }


def _statistics_line(statistics: Mapping[str, Any]) -> str:
    """The one-line statistics trace: test, n, padj/p, effect size."""
    parts = [f"test={statistics.get('test')}", f"n={statistics.get('n')}"]
    padj = statistics.get("padj")
    p_value = statistics.get("p_value")
    if padj is not None:
        parts.append(f"padj={padj:g}")
    elif p_value is not None:
        parts.append(f"p={p_value:g}")
    effect = statistics.get("effect_size")
    if isinstance(effect, (int, float)) and not isinstance(effect, bool):
        parts.append(f"effect={effect:g}")
    elif effect:
        parts.append(f"effect={effect}")
    return ", ".join(parts)


def _render_goal(goal: Mapping[str, Any]) -> str:
    """The goal section: objective, phase, budget, criteria, checkpoints."""
    lines = [f"- objective: {goal.get('objective')}"]
    phase = str(goal.get("phase") or "unknown")
    rounds = _count(goal.get("rounds"))
    max_rounds = _count(goal.get("max_rounds"))
    budget = f"{rounds}/{max_rounds}" if max_rounds else str(rounds)
    lines.append(f"- phase: {phase}; rounds: {budget}")
    criteria = goal.get("criteria") or []
    if criteria:
        lines.append("- criteria: " + "; ".join(str(item) for item in criteria))
    lines.extend(f"- checkpoint: {text}" for text in goal.get("checkpoints") or [])
    return "### Цель\n" + "\n".join(lines)


def _render_hypothesis(hypothesis: Mapping[str, Any]) -> str:
    """One hypothesis line: id, status, statement, evidence, statistics."""
    line = f"- {hypothesis.get('id')} [{hypothesis.get('status')}] {hypothesis.get('text')}"
    evidence = hypothesis.get("evidence") or []
    if evidence:
        line += " (evidence: " + ", ".join(str(item) for item in evidence) + ")"
    statistics = hypothesis.get("statistics")
    if isinstance(statistics, Mapping):
        line += " — stats: " + _statistics_line(statistics)
    return line


def _rejected(hypotheses: Sequence[Mapping[str, Any]]) -> list[str]:
    """Closed paths worth remembering: a refuted hypothesis and what refuted it."""
    lines = [
        f"- {hypothesis.get('id')} {hypothesis.get('text')} — {hypothesis.get('note')}"
        for hypothesis in hypotheses
        if hypothesis.get("status") in REJECTED_STATUSES and hypothesis.get("note")
    ]
    return lines[:MAX_REJECTED]


def _render(state: Mapping[str, Any]) -> str:
    """The markdown block; empty when the session has nothing scientific yet."""
    sections: list[str] = []
    goal = state.get("goal")
    if isinstance(goal, Mapping):
        sections.append(_render_goal(goal))
    hypotheses = state.get("hypotheses") or []
    if hypotheses:
        lines = [_render_hypothesis(hypothesis) for hypothesis in hypotheses]
        sections.append("### Гипотезы\n" + "\n".join(lines))
    datasets = state.get("datasets") or []
    if datasets:
        lines = [
            f"- \u0060{item['path']}\u0060 ({_human_size(int(item['size']))})" for item in datasets
        ]
        sections.append("### Канонические датасеты\n" + "\n".join(lines))
    signals = state.get("signals") or []
    if signals:
        sections.append(
            "### Конфаундеры и негативные результаты\n" + "\n".join(f"- {line}" for line in signals)
        )
    rejected = _rejected(hypotheses)
    if rejected:
        sections.append("### Отвергнутые пути\n" + "\n".join(rejected))
    if not sections:
        return ""
    return "## Research state\n\n" + "\n\n".join(sections)


def render_research_state(
    store: SessionStore,
    session_id: str,
    *,
    workspace: str | Path | None = None,
    max_chars: int = 4000,
) -> str:
    """A compact markdown block of the session's scientific state (may be empty).

    The block is rebuilt from the durable facts every call, never cached in
    memory: a hypothesis closed in the same turn must show up in the next one.
    The workspace adds the canonical data files; without it the block shows the
    corpus and the goal only. The result never exceeds max_chars and an
    unreadable store yields an empty string, so a prompt can always be built.

    Args:
        store: Durable store owning the facts and the corpus tables.
        session_id: Session whose goal and corpus are rendered.
        workspace: Root scanned for canonical datasets, or None to skip the scan.
        max_chars: Hard cap on the block length.

    Returns:
        The markdown block, or an empty string when there is nothing to show.
    """
    if max_chars <= 0:
        return ""
    try:
        block = _render(_collect(store, session_id, workspace))
    except Exception:
        return ""
    if len(block) > max_chars:
        block = block[: max(0, max_chars - 1)].rstrip() + "…"
    return block


def _stable_goal(goal: object) -> dict[str, Any] | None:
    """The goal without its volatile fields: the round counters move every turn."""
    if not isinstance(goal, Mapping):
        return None
    return {
        "objective": goal.get("objective"),
        "phase": goal.get("phase"),
        "criteria": goal.get("criteria"),
        "checkpoints": goal.get("checkpoints"),
    }


def research_state_fingerprint(
    store: SessionStore, session_id: str, *, workspace: str | Path | None = None
) -> str:
    """sha256 of the stable research state, for prompt-cache-aware injection.

    Volatile fields are dropped on purpose: the rounds spent and the round
    budget move every turn without the science moving, and a fingerprint that
    moves with them would break the provider's prompt cache on every step. A
    hypothesis status, its statistics, the goal objective and the dataset
    listing are what a re-render is actually for. An unreadable store yields an
    empty string, so a caller can treat "no fingerprint" as "nothing to inject".
    """
    try:
        state = _collect(store, session_id, workspace)
        stable = {
            "goal": _stable_goal(state.get("goal")),
            "hypotheses": [
                {
                    "id": hypothesis.get("id"),
                    "status": hypothesis.get("status"),
                    "text": hypothesis.get("text"),
                    "evidence": hypothesis.get("evidence"),
                    "statistics": hypothesis.get("statistics"),
                }
                for hypothesis in state.get("hypotheses") or []
            ],
            "signals": state.get("signals") or [],
            "datasets": state.get("datasets") or [],
        }
        body = json.dumps(stable, ensure_ascii=False, sort_keys=True)
    except Exception:
        return ""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()
