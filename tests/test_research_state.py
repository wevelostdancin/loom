"""Research State: the scientific frame that survives compaction.

A compacted conversation keeps paths and ids and drops the frame: which
hypotheses still stand, what was rejected and why, which files are the canonical
data. These tests pin the rendered block, its dataset scan, and the fingerprint
that keeps the prompt byte-identical while only the round counter moves.
"""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from loom.agent.research_state import render_research_state, research_state_fingerprint
from loom.corpus.models import Claim
from loom.corpus.service import attach_claim, attach_entity, update_hypothesis
from loom.server.store import SessionStore


@pytest.fixture()
def store(tmp_path: Path) -> Generator[SessionStore, None, None]:
    s = SessionStore(str(tmp_path / "loom.db"))
    s.create_session("s1", source="interactive", agent_mode="explore")
    yield s
    s.close()


def _goal(**overrides: Any) -> dict[str, Any]:
    goal: dict[str, Any] = {
        "id": "g1",
        "objective": "Find maize drought markers",
        "phase": "active",
        "rounds": 3,
        "max_rounds": 32,
        "criteria": ["DE genes reproducible", "negative control clean"],
        "checkpoints": [
            {"at": "2026-11-10T10:00:00+00:00", "note": f"checkpoint {index}", "actor": "agent"}
            for index in range(4)
        ],
    }
    goal.update(overrides)
    return goal


def _hypothesis(store: SessionStore, text: str) -> str:
    return attach_entity(store, "hypothesis", {"text": text}, session_id="s1")


def _note(store: SessionStore, text: str, run_id: str = "run-1") -> str:
    return attach_entity(
        store, "experiment_note", {"text": text, "run_id": run_id}, session_id="s1"
    )


def _statistics(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "test": "Welch t-test",
        "n": 12,
        "effect_size": -1.8,
        "p_value": 0.004,
        "padj": 0.012,
        "confounders_checked": ["batch"],
        "negative_control": "shuffled labels gave no enrichment",
    }
    payload.update(overrides)
    return payload


def test_the_block_carries_the_goal_hypotheses_datasets_and_confounders(
    store: SessionStore, tmp_path: Path
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "expr.h5ad").write_bytes(b"x" * 2048)
    (workspace / "reads.vcf").write_text("##fileformat=VCFv4.2")
    (workspace / "notes.txt").write_text("not a dataset")
    (workspace / "trap.csv").mkdir()
    nested = workspace / "nested"
    nested.mkdir()
    (nested / "counts.tsv").write_text("gene count")
    deep = nested / "deep"
    deep.mkdir()
    (deep / "meta.parquet").write_bytes(b"parquet")
    deeper = deep / "deeper"
    deeper.mkdir()
    (deeper / "too_deep.csv").write_text("a,b")
    skipped = workspace / "node_modules"
    skipped.mkdir()
    (skipped / "x.csv").write_text("a")
    store.set_fact("s1", "goal_state", _goal())

    supported = _hypothesis(store, "Drought induces ABA biosynthesis")
    supporting_note = _note(store, "ABA rose 3.1x in the drought arm")
    update_hypothesis(
        store,
        supported,
        status="supported",
        evidence_ids=[supporting_note],
        note="the drought arm showed the expected induction",
        statistics=_statistics(),
        session_id="s1",
    )
    refuted = _hypothesis(store, "Drought depletes root suberin")
    refuting_note = _note(
        store, "suberin unchanged; batch effect explains the earlier drop", "run-2"
    )
    update_hypothesis(
        store,
        refuted,
        status="refuted",
        evidence_ids=[refuting_note],
        note="batch effect, not biology",
        statistics=_statistics(test="limma", n=8, effect_size=0.2, p_value=0.4, padj=None),
        session_id="s1",
    )
    paper = attach_entity(
        store,
        "paper",
        {"title": "Suberin under drought", "authors": ["Li, Q."], "year": 2024, "abstract": ""},
        session_id="s1",
    )
    attach_claim(
        store,
        Claim(
            text="negative control showed no enrichment",
            paper_id=paper,
            locator="section:Results#p2",
            quote="the negative control showed no enrichment",
        ),
        session_id="s1",
    )
    # Another session's hypothesis must not leak into this block.
    store.create_session("s2", source="interactive", agent_mode="explore")
    attach_entity(store, "hypothesis", {"text": "Other session hypothesis"}, session_id="s2")

    block = render_research_state(store, "s1", workspace=str(workspace))

    assert block.startswith("## Research state")
    assert "### Цель" in block
    assert "objective: Find maize drought markers" in block
    assert "phase: active; rounds: 3/32" in block
    assert "criteria: DE genes reproducible; negative control clean" in block
    assert "checkpoint 3" in block
    assert "checkpoint 0" not in block
    assert "### Гипотезы" in block
    assert f"- {supported} [supported] Drought induces ABA biosynthesis" in block
    assert supporting_note in block
    assert "stats: test=Welch t-test, n=12, padj=0.012, effect=-1.8" in block
    assert f"- {refuted} [refuted] Drought depletes root suberin" in block
    assert "stats: test=limma, n=8, p=0.4, effect=0.2" in block
    assert "Other session hypothesis" not in block
    assert "### Канонические датасеты" in block
    assert "expr.h5ad" in block and "(2.0 KB)" in block
    assert "nested/counts.tsv" in block
    assert "nested/deep/meta.parquet" in block
    assert "too_deep.csv" not in block
    assert "notes.txt" not in block
    assert "trap.csv" not in block
    assert "node_modules" not in block
    assert "### Конфаундеры и негативные результаты" in block
    assert "batch effect" in block
    assert "[claim] negative control showed no enrichment" in block
    assert "### Отвергнутые пути" in block
    assert "batch effect, not biology" in block
    assert len(block) <= 4000
    # Without a workspace the block still shows the corpus, but not the files.
    assert "expr.h5ad" not in render_research_state(store, "s1")


def test_the_fingerprint_is_stable_while_only_the_rounds_move(store: SessionStore) -> None:
    store.set_fact("s1", "goal_state", _goal())

    before = research_state_fingerprint(store, "s1")
    store.set_fact("s1", "goal_state", _goal(rounds=9, max_rounds=64))
    after = research_state_fingerprint(store, "s1")

    assert len(before) == 64
    assert before == after
    # The rendered block does show the new counter: only the hash ignores it.
    assert "rounds: 9/64" in render_research_state(store, "s1")


def test_the_fingerprint_changes_when_a_hypothesis_closes(store: SessionStore) -> None:
    hypothesis = _hypothesis(store, "Drought raises ABA")
    note = _note(store, "ABA rose 3.1x in the drought arm")

    before = research_state_fingerprint(store, "s1")
    update_hypothesis(
        store,
        hypothesis,
        status="supported",
        evidence_ids=[note],
        note="drought arm induction",
        statistics=_statistics(),
        session_id="s1",
    )
    after = research_state_fingerprint(store, "s1")

    assert before != after


def test_an_empty_session_renders_nothing(store: SessionStore) -> None:
    assert render_research_state(store, "s1") == ""
    assert render_research_state(store, "nobody") == ""
    fingerprint = research_state_fingerprint(store, "nobody")
    assert len(fingerprint) == 64
    assert research_state_fingerprint(store, "nobody") == fingerprint


def test_a_broken_store_yields_an_empty_block_and_no_fingerprint() -> None:
    class BrokenStore:
        def get_fact(self, session_id: str, kind: str) -> dict[str, object]:
            raise RuntimeError("database is locked")

    broken = BrokenStore()

    assert render_research_state(broken, "s1") == ""  # type: ignore[arg-type]
    assert research_state_fingerprint(broken, "s1") == ""  # type: ignore[arg-type]


def test_a_corrupt_goal_fact_is_ignored(store: SessionStore) -> None:
    store.set_fact("s1", "goal_state", "{not json")

    assert render_research_state(store, "s1") == ""


def test_the_block_is_capped(store: SessionStore) -> None:
    store.set_fact("s1", "goal_state", _goal())
    _hypothesis(store, "Drought raises ABA")

    block = render_research_state(store, "s1", max_chars=100)

    assert len(block) <= 100
    assert block.endswith("…")
    assert render_research_state(store, "s1", max_chars=0) == ""
