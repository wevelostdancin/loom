"""Contract tests for the forked semantic code index (tools/loom-index/loomrag.py).

The tool is a standalone script rather than part of the ``loom`` package, so it
is loaded by path. Embeddings are monkeypatched everywhere: these tests must not
load the MLX model, and ranking has to be deterministic.

The behaviours under test are the ones that made the index unreliable:

* a clean index must be provably fresh, and a check must not need write access;
* an edit that keeps the size *and* the mtime (``git checkout``, coarse
  filesystems, an editor restoring timestamps) must still be detected;
* a file that produces no chunks must not look like drift forever;
* a query with no real match must say so instead of returning a confident
  wrong file;
* a read-only database (the sandbox case) must still be searchable.
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import json
import os
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "loom-index" / "loomrag.py"
DIM = 1024

_SOURCE = "def alpha_reads():\n    return 'R1'\n\n\ndef beta_writes():\n    return 'R2'\n"


@pytest.fixture(scope="module")
def loomrag():
    spec = importlib.util.spec_from_file_location("loomrag_tool", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # ``from __future__ import annotations`` + dataclasses resolve annotations
    # through sys.modules, so the module has to be registered before exec.
    sys.modules["loomrag_tool"] = module
    spec.loader.exec_module(module)
    return module


def _unit(seed: str) -> np.ndarray:
    digest = hashlib.sha256(seed.encode()).digest()
    rng = np.random.default_rng(int.from_bytes(digest[:8], "little"))
    vec = rng.standard_normal(DIM).astype(np.float32)
    return vec / np.linalg.norm(vec)


@pytest.fixture
def embed(loomrag, monkeypatch):
    """Deterministic embeddings: same text -> same unit vector."""

    def fake(texts, progress=None):
        return np.stack([_unit(t) for t in texts]) if texts else np.zeros((0, DIM), np.float32)

    monkeypatch.setattr(loomrag, "embed_texts", fake)
    return monkeypatch


@pytest.fixture
def counted(loomrag, monkeypatch):
    """Deterministic embeddings that record what was embedded, so reuse is provable."""
    docs: list[str] = []

    def fake(texts, progress=None):
        docs.extend(texts)
        return np.stack([_unit(t) for t in texts]) if texts else np.zeros((0, DIM), np.float32)

    monkeypatch.setattr(loomrag, "embed_texts", fake)
    return docs


def build(loomrag, root: Path, index: Path, *extra: str) -> dict:
    code = loomrag.main(["--index", str(index), "build", "--root", str(root), *extra])
    assert code == 0
    return code


def last_json(capsys) -> dict:
    out = capsys.readouterr().out.strip().splitlines()
    assert out, "build printed nothing"
    return json.loads(out[-1])


def all_chunk_text(index: Path) -> str:
    db = sqlite3.connect(index / "index.db")
    try:
        return "\n".join(r[0] for r in db.execute("SELECT text FROM chunks"))
    finally:
        db.close()


def pin_vector(index: Path, vec: np.ndarray) -> None:
    """Force every chunk vector, so ranking is fully controlled by the test."""
    db = sqlite3.connect(index / "index.db")
    try:
        db.execute("UPDATE chunks SET vec = ?", (sqlite3.Binary(vec.astype(np.float32).tobytes()),))
        db.commit()
    finally:
        db.close()


def test_build_and_clean_check_are_stable(loomrag, embed, tmp_path, capsys) -> None:
    root, index = tmp_path / "repo", tmp_path / "idx"
    root.mkdir()
    (root / "a.py").write_text(_SOURCE, encoding="utf-8")
    (root / "notes.md").write_text("# notes\nplain text\n", encoding="utf-8")

    build(loomrag, root, index)
    assert last_json(capsys)["files"]["added"] == 2

    build(loomrag, root, index, "--if-stale")
    assert last_json(capsys)["stale"] is False


def test_clean_check_does_not_need_write_access(loomrag, embed, tmp_path, capsys) -> None:
    root, index = tmp_path / "repo", tmp_path / "idx"
    root.mkdir()
    (root / "a.py").write_text(_SOURCE, encoding="utf-8")
    build(loomrag, root, index)
    capsys.readouterr()

    db_file = index / "index.db"
    before = db_file.stat().st_mtime_ns
    os.chmod(db_file, 0o444)
    os.chmod(index, 0o555)
    try:
        build(loomrag, root, index, "--if-stale")
        assert last_json(capsys)["stale"] is False
        assert loomrag.main(["--index", str(index), "search", "reads", "-k", "3"]) == 0
    finally:
        os.chmod(index, 0o755)
        os.chmod(db_file, 0o644)
    assert db_file.stat().st_mtime_ns == before


def test_same_size_edit_with_preserved_mtime_is_detected(loomrag, embed, tmp_path, capsys) -> None:
    root, index = tmp_path / "repo", tmp_path / "idx"
    root.mkdir()
    target = root / "a.py"
    target.write_text(_SOURCE, encoding="utf-8")
    build(loomrag, root, index)
    assert "R1" in all_chunk_text(index)

    stat = target.stat()
    target.write_text(_SOURCE.replace("R1", "R3"), encoding="utf-8")  # same length
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))  # same mtime

    build(loomrag, root, index, "--if-stale")
    assert last_json(capsys)["stale"] is True
    assert "R3" in all_chunk_text(index)


def test_chunkless_file_is_recorded_once(loomrag, embed, tmp_path, capsys) -> None:
    root, index = tmp_path / "repo", tmp_path / "idx"
    root.mkdir()
    (root / "a.py").write_text(_SOURCE, encoding="utf-8")
    (root / "empty.md").write_text("", encoding="utf-8")

    build(loomrag, root, index)
    capsys.readouterr()
    for _ in range(2):
        build(loomrag, root, index, "--if-stale")
        assert last_json(capsys)["stale"] is False


def test_search_flags_a_stale_tree(loomrag, embed, tmp_path, capsys) -> None:
    root, index = tmp_path / "repo", tmp_path / "idx"
    root.mkdir()
    target = root / "a.py"
    target.write_text(_SOURCE, encoding="utf-8")
    build(loomrag, root, index)
    capsys.readouterr()

    target.write_text(_SOURCE + "\n\ndef gamma():\n    return 3\n", encoding="utf-8")
    assert loomrag.main(["--index", str(index), "search", "reads", "-k", "3"]) == 0
    assert "STALE" in capsys.readouterr().err

    assert loomrag.main(["--index", str(index), "search", "reads", "-k", "3", "--strict"]) == 3


def test_low_confidence_query_is_refused_not_guessed(loomrag, embed, tmp_path, capsys) -> None:
    root, index = tmp_path / "repo", tmp_path / "idx"
    root.mkdir()
    (root / "a.py").write_text(_SOURCE, encoding="utf-8")
    build(loomrag, root, index)
    pin_vector(index, _unit("chunk-vector"))

    embed.setattr(loomrag, "embed_texts", lambda texts, progress=None: np.stack([_unit("far")]))
    code = loomrag.main(["--index", str(index), "search", "zzzqqq unrelated prose", "-k", "3"])
    assert code == 2
    assert "no confident match" in capsys.readouterr().err


def test_exact_symbol_clears_the_confidence_gate(loomrag, embed, tmp_path, capsys) -> None:
    root, index = tmp_path / "repo", tmp_path / "idx"
    root.mkdir()
    (root / "a.py").write_text(_SOURCE, encoding="utf-8")
    build(loomrag, root, index)
    pin_vector(index, _unit("chunk-vector"))

    embed.setattr(loomrag, "embed_texts", lambda texts, progress=None: np.stack([_unit("far")]))
    code = loomrag.main(["--index", str(index), "search", "alpha_reads", "-k", "3"])
    assert code == 0
    assert "alpha_reads" in capsys.readouterr().out


def test_fallback_grep_is_capped(loomrag, embed, tmp_path, capsys) -> None:
    root, index = tmp_path / "repo", tmp_path / "idx"
    root.mkdir()
    (root / "noise.py").write_text(
        "\n".join(f"MARKER_{i} = {i}" for i in range(80)), encoding="utf-8"
    )
    build(loomrag, root, index)
    pin_vector(index, _unit("chunk-vector"))
    capsys.readouterr()

    embed.setattr(loomrag, "embed_texts", lambda texts, progress=None: np.stack([_unit("far")]))
    code = loomrag.main(
        ["--index", str(index), "search", "MARKER_zzz", "-k", "3", "--fallback-grep"]
    )
    captured = capsys.readouterr()
    assert code == 2
    assert "MARKER" in captured.out
    assert len(captured.out.splitlines()) <= loomrag.FALLBACK_MAX_LINES + 2


_TWO = "def alpha():\n    return 'A1'\n\n\ndef beta():\n    return 'B1'\n"


def test_only_the_changed_chunk_is_re_embedded(loomrag, counted, tmp_path, capsys) -> None:
    root, index = tmp_path / "repo", tmp_path / "idx"
    root.mkdir()
    target = root / "m.py"
    target.write_text(_TWO, encoding="utf-8")
    build(loomrag, root, index)
    assert len(counted) == 2

    counted.clear()
    target.write_text(_TWO.replace("A1", "A2"), encoding="utf-8")
    build(loomrag, root, index)
    report = last_json(capsys)

    assert report["embedded"] == 1
    assert report["reused"] == 1
    assert len(counted) == 1
    assert "alpha" in counted[0]
    assert "beta" not in counted[0]


def test_force_bypasses_the_cache(loomrag, counted, tmp_path, capsys) -> None:
    root, index = tmp_path / "repo", tmp_path / "idx"
    root.mkdir()
    (root / "m.py").write_text(_TWO, encoding="utf-8")
    build(loomrag, root, index)

    counted.clear()
    build(loomrag, root, index, "--force")
    report = last_json(capsys)

    assert report["embedded"] == 2
    assert report["reused"] == 0


def test_a_legacy_index_is_upgraded_without_re_embedding(
    loomrag, counted, tmp_path, capsys
) -> None:
    root, index = tmp_path / "repo", tmp_path / "idx"
    root.mkdir()
    target = root / "m.py"
    target.write_text(_TWO, encoding="utf-8")
    build(loomrag, root, index)

    # Rewind storage to the pre-cache shape: no chunk hashes, no vector table.
    db = sqlite3.connect(index / "index.db")
    db.execute("DROP TABLE vectors")
    db.execute("ALTER TABLE chunks DROP COLUMN sha")
    db.commit()
    db.close()

    counted.clear()
    target.write_text(_TWO.replace("A1", "A2"), encoding="utf-8")
    build(loomrag, root, index)
    report = last_json(capsys)

    assert report["embedded"] == 1  # only the edited chunk
    assert report["reused"] == 1  # the untouched one came from the migrated cache


def test_build_lock_is_exclusive(loomrag, tmp_path) -> None:
    index = tmp_path / "idx"
    with loomrag.build_lock(index):
        assert (index / ".build.lock").exists()
        other = (index / ".build.lock").open("w")
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            other.close()
