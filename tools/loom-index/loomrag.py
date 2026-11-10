#!/usr/bin/env python3
"""Semantic code index for a source tree, backed by a local MLX embedding model.

Single-file CLI: build / update / search / show / stats.

Design notes
------------
* Chunks are function-sized (AST for Python, line windows otherwise), so a hit
  points at a symbol rather than a whole file.
* Storage is SQLite + float32 blobs; ~4k chunks x 1024 dims is 16 MB, and a
  brute-force dot product over that is a few milliseconds. No vector DB needed.
* Ranking is hybrid: cosine similarity plus a lexical boost, because embeddings
  are bad at exact identifiers (`admission_controller`) which dominate code search.
* Freshness is checked, never assumed: ``build --if-stale`` compares the stored
  rows with the tree (mtime, size, and sha when the two agree) and writes
  nothing when they match; ``search`` reports STALE and refuses a query whose
  best cosine is too low to trust, instead of returning a confident wrong file.
* Checks are read-only: readers open the index with ``mode=ro``, so searching
  works on a read-only filesystem and a clean check touches no bytes.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

import numpy as np

MODEL = os.environ.get("LOOM_EMBED_MODEL", "mlx-community/Qwen3-Embedding-0.6B-4bit-DWQ")
MAX_BATCH = 64
MAX_TOKENS = 256

EXCLUDE_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".serena",
    ".idea",
    ".vscode",
    "dist",
    "build",
    "runs",
    "loom_work",
    "work",
    "results",
    ".uv-cache",
    "uv-cache",
    ".loom-index",
    ".worktrees",
    ".superpowers",
    "playwright-report",
    "test-results",
    ".DS_Store",
}
EXTS = {".py", ".ts", ".tsx", ".js", ".jsx", ".md", ".sql", ".yml", ".yaml", ".toml"}
MAX_FILE_BYTES = 400_000
WINDOW, OVERLAP = 60, 12
BIG_FUNC, BIG_FUNC_WINDOW = 120, 80

TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")

#: Below this best-cosine (and without an exact symbol match) a query is
#: reported as a miss: the index answers "not here" instead of guessing.
MIN_COS = 0.55
#: A grep fallback is a hint, not a dump: cap it so it cannot flood a context.
FALLBACK_MAX_LINES = 20


# ---------------------------------------------------------------- chunking


def _window(lines, path, start_no, kind, symbol):
    out, i = [], 0
    while i < len(lines):
        block = lines[i : i + WINDOW]
        if not "".join(block).strip():
            i += WINDOW - OVERLAP
            continue
        out.append(
            {
                "path": path,
                "start": start_no + i,
                "end": start_no + i + len(block) - 1,
                "kind": kind,
                "symbol": symbol,
                "text": "".join(block),
            }
        )
        i += WINDOW - OVERLAP
    return out


def _split_big(lines, path, start_no, kind, symbol):
    """A function too long to embed at once becomes overlapping windows."""
    out = []
    i = 0
    part = 1
    while i < len(lines):
        block = lines[i : i + BIG_FUNC_WINDOW]
        out.append(
            {
                "path": path,
                "start": start_no + i,
                "end": start_no + i + len(block) - 1,
                "kind": kind,
                "symbol": f"{symbol}#{part}",
                "text": "".join(block),
            }
        )
        if i + BIG_FUNC_WINDOW >= len(lines):
            break
        i += BIG_FUNC_WINDOW - OVERLAP
        part += 1
    return out


def chunk_python(text, path):
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return _window(text.splitlines(keepends=True), path, 1, "text", "")
    lines = text.splitlines(keepends=True)
    chunks = []

    def node_chunk(node, kind, symbol, depth_parent=None):
        start = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
        end = getattr(node, "end_lineno", node.lineno)
        body = lines[start - 1 : end]
        if end - start + 1 > BIG_FUNC:
            chunks.extend(_split_big(body, path, start, kind, symbol))
        else:
            chunks.append(
                {
                    "path": path,
                    "start": start,
                    "end": end,
                    "kind": kind,
                    "symbol": symbol,
                    "text": "".join(body),
                }
            )

    # module header (imports, constants, docstring)
    header_end = min([n.lineno for n in tree.body if hasattr(n, "lineno")] or [1]) - 1
    header = "".join(lines[:header_end])
    if len([line for line in header.splitlines() if line.strip()]) > 2:
        chunks.append(
            {
                "path": path,
                "start": 1,
                "end": max(1, header_end),
                "kind": "module",
                "symbol": path.split("/")[-1],
                "text": header,
            }
        )

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node_chunk(node, "function", node.name)
        elif isinstance(node, ast.ClassDef):
            node_chunk(node, "class", node.name)
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    node_chunk(sub, "method", f"{node.name}.{sub.name}")
    if not chunks:
        return _window(lines, path, 1, "text", "")
    return chunks


def chunk_file(path_abs, root):
    rel = str(path_abs.relative_to(root))
    try:
        text = path_abs.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return []
    if path_abs.suffix == ".py":
        return chunk_python(text, rel)
    return _window(text.splitlines(keepends=True), rel, 1, "text", "")


def walk(root, path_filter=None):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in EXCLUDE_DIRS and not d.startswith("loom_work")
        )
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            if p.suffix not in EXTS or fn == ".DS_Store":
                continue
            try:
                if p.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            if path_filter and path_filter not in str(p):
                continue
            yield p


# ---------------------------------------------------------------- embeddings

_ENCODER = None


def encoder():
    global _ENCODER
    if _ENCODER is None:
        import mlx.core as mx
        from mlx_embeddings import generate, load

        model, tok = load(MODEL)
        _ENCODER = (mx, load, generate, model, tok)
        assert _ENCODER
    return _ENCODER


def embed_texts(texts: list[str], progress=None) -> np.ndarray:
    """Normalized float32 matrix; bfloat16 output is cast before numpy sees it."""
    _mx, _load, generate, model, tok = encoder()
    import mlx.core as mx_mod

    if not texts:
        return np.zeros((0, 1024), dtype=np.float32)

    # Sort by length so each batch pads to a similar length instead of the global max.
    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    m = np.zeros((len(texts), 1024), dtype=np.float32)
    for i in range(0, len(order), MAX_BATCH):
        idx = order[i : i + MAX_BATCH]
        out = generate(
            model, tok, texts=[texts[j] for j in idx], padding=True, max_length=MAX_TOKENS
        )
        m[idx] = np.array(out.text_embeds.astype(mx_mod.float32), dtype=np.float32)
        mx_mod.clear_cache()
        if progress:
            progress(min(i + MAX_BATCH, len(order)), len(order))
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return m / norms


def doc_text(path: str, symbol: str, text: str) -> str:
    """The string that is embedded: path and symbol are cheap context."""
    head = path + (f" :: {symbol}" if symbol else "")
    return f"{head}\n{text}"


def embed_doc(chunk) -> str:
    return doc_text(chunk["path"], chunk["symbol"], chunk["text"])


# ---------------------------------------------------------------- storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
  path TEXT PRIMARY KEY, mtime REAL, size INTEGER, sha TEXT, indexed_at REAL);
CREATE TABLE IF NOT EXISTS chunks(
  id INTEGER PRIMARY KEY, path TEXT, start INTEGER, "end" INTEGER,
  kind TEXT, symbol TEXT, text TEXT, vec BLOB, sha TEXT);
CREATE INDEX IF NOT EXISTS chunks_path ON chunks(path);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS vectors(sha TEXT PRIMARY KEY, vec BLOB);
"""


def connect(index_dir: Path, *, write: bool = True):
    """Open the index; readers get a read-only handle.

    A search must never require write access: the same tool has to work on a
    read-only checkout and inside a sandbox that only allows reads. Writes are
    therefore opt-in, and a missing index is an error rather than an empty one.
    """
    db_path = index_dir / "index.db"
    if not write:
        if not db_path.exists():
            raise FileNotFoundError(f"no index at {db_path}: run build first")
        return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    index_dir.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(db_path)
    db.executescript(SCHEMA)
    _migrate(db)
    return db


def sha_text(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _migrate(db) -> None:
    """Upgrade an older index without re-embedding anything.

    Chunk text hashes make the vector cache addressable, and the cache is
    seeded from the vectors already stored, so an upgrade costs a copy of the
    existing blobs instead of a full rebuild.
    """
    columns = {row[1] for row in db.execute("PRAGMA table_info(chunks)")}
    with db:
        if "sha" not in columns:
            db.execute("ALTER TABLE chunks ADD COLUMN sha TEXT")
            rows = db.execute("SELECT id, path, symbol, text FROM chunks").fetchall()
            db.executemany(
                "UPDATE chunks SET sha = ? WHERE id = ?",
                [
                    (sha_text(doc_text(path, symbol or "", text)), chunk_id)
                    for chunk_id, path, symbol, text in rows
                ],
            )
        if db.execute("SELECT count(*) FROM vectors").fetchone()[0] == 0:
            db.execute(
                "INSERT OR REPLACE INTO vectors(sha, vec) "
                "SELECT sha, vec FROM chunks WHERE sha IS NOT NULL"
            )


def cached_vectors(db) -> dict[str, np.ndarray]:
    """Chunk-text hash -> unit vector, so unchanged chunks are never re-embedded."""
    return {
        sha: np.frombuffer(blob, dtype=np.float32)
        for sha, blob in db.execute("SELECT sha, vec FROM vectors")
    }


@contextmanager
def build_lock(index_dir: Path):
    """Serialize writers; a read-only index simply has no lock to take.

    Two sessions searching at once must not race the same rebuild: the loser
    waits here, then re-checks staleness and finds the work already done.
    """
    try:
        index_dir.mkdir(parents=True, exist_ok=True)
        handle = open(index_dir / ".build.lock", "w")  # noqa: SIM115 - held for the build
    except OSError:
        yield
        return
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def file_sha(p: Path) -> str:
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


@dataclass(frozen=True)
class Drift:
    """How the tree differs from the index: re-embed these, forget those."""

    changed: list[tuple[str, Path, os.stat_result]]
    removed: list[str]
    total: int

    @property
    def clean(self) -> bool:
        return not self.changed and not self.removed

    @property
    def paths(self) -> list[str]:
        return [rel for rel, _path, _stat in self.changed]

    @property
    def count(self) -> int:
        return len(self.changed) + len(self.removed)


def _still_current(path: Path, st: os.stat_result, row: tuple[float, int, str]) -> bool:
    """True when the stored row still describes these bytes.

    mtime and size are the cheap gate; the sha settles what that gate cannot:
    an edit that keeps both (``git checkout``, an editor restoring timestamps, a
    filesystem with coarse mtime). A row written before sha was stored counts as
    changed, so a legacy index is re-embedded once instead of being trusted.
    """
    mtime, size, sha = row
    if mtime != st.st_mtime or size != st.st_size:
        return False
    return bool(sha) and file_sha(path) == sha


def known_files(db) -> dict[str, tuple[float, int, str]]:
    rows = db.execute("SELECT path, mtime, size, sha FROM files")
    return {row[0]: (row[1], row[2], row[3]) for row in rows}


def scan(
    root: Path, known: dict[str, tuple[float, int, str]], path_filter=None, *, force: bool = False
) -> Drift:
    """Compare the tree with the index by walking it once."""
    changed: list[tuple[str, Path, os.stat_result]] = []
    seen: set[str] = set()
    for path in walk(root, path_filter):
        rel = str(path.relative_to(root))
        seen.add(rel)
        try:
            st = path.stat()
        except OSError:
            continue
        row = known.get(rel)
        if not force and row is not None and _still_current(path, st, row):
            continue
        changed.append((rel, path, st))
    removed = [rel for rel in known if rel not in seen]
    return Drift(changed=changed, removed=removed, total=len(seen))


def index_root(db, index_dir: Path) -> Path | None:
    """The tree this index describes, taken from the index itself."""
    meta = dict(db.execute("SELECT k, v FROM meta").fetchall())
    raw = meta.get("root") or os.environ.get("LOOM_ROOT")
    if not raw:
        return None
    root = Path(raw).expanduser()
    return root if root.is_dir() else None


def _stale_report(root: Path, index_dir: Path, path_filter=None) -> tuple[Drift, int] | None:
    """(drift, chunk count) when the index can be read, else None."""
    try:
        db = connect(index_dir, write=False)
    except (FileNotFoundError, sqlite3.OperationalError):
        return None
    with closing(db):
        chunks = db.execute("SELECT count(*) FROM chunks").fetchone()[0]
        return scan(root, known_files(db), path_filter), chunks


def cmd_build(args):
    root = Path(args.root).expanduser().resolve()
    index_dir = Path(args.index).expanduser().resolve()
    with build_lock(index_dir):
        return _build(args, root, index_dir)


def _build(args, root: Path, index_dir: Path) -> int:
    probe = _stale_report(root, index_dir, args.path_filter) if args.if_stale else None
    if probe is not None and probe[0].clean:
        # Nothing to do: return before opening a write handle, so a check on a
        # read-only checkout, or in a read-only sandbox, still succeeds.
        drift, chunks = probe
        print(
            json.dumps(
                {
                    "root": str(root),
                    "index": str(index_dir),
                    "stale": False,
                    "changed": 0,
                    "removed": 0,
                    "chunks": chunks,
                },
                ensure_ascii=False,
            )
        )
        return 0

    db = connect(index_dir)
    t0 = time.perf_counter()
    known = known_files(db)
    drift = scan(root, known, args.path_filter, force=args.force)
    pending = [(rel, path, st, chunk_file(path, root)) for rel, path, st in drift.changed]
    flat = [
        (rel, chunk, sha_text(doc_text(chunk["path"], chunk["symbol"], chunk["text"])))
        for rel, _path, _st, chunks in pending
        for chunk in chunks
    ]
    added = sum(1 for rel, _p, _s, _c in pending if rel not in known)
    updated = len(pending) - added
    unchanged = len(known) - len(drift.removed) - updated

    # Chunk-level reuse: an edit inside one function must not re-embed the
    # other 55 chunks of the same file. A body that did not change keeps the
    # vector it already had, whatever else happened to the file.
    cache = {} if args.force else cached_vectors(db)
    todo = [(rel, chunk, sha) for rel, chunk, sha in flat if sha not in cache]
    if todo:

        def report(done, total):
            print(
                f"  embedding {done}/{total} chunks ({100 * done // total}%)",
                file=sys.stderr,
                flush=True,
            )

        fresh = embed_texts([embed_doc(chunk) for _rel, chunk, _sha in todo], progress=report)
    else:
        fresh = np.zeros((0, 1024), dtype=np.float32)
    fresh_by_sha = {sha: vec for (_rel, _chunk, sha), vec in zip(todo, fresh, strict=True)}

    def vec_of(sha: str) -> np.ndarray:
        return cache[sha] if sha in cache else fresh_by_sha[sha]

    files_rows = [
        (rel, st.st_mtime, st.st_size, file_sha(path), time.time())
        for rel, path, st, _chunks in pending
    ]

    with db:
        for rel in drift.removed:
            db.execute("DELETE FROM chunks WHERE path = ?", (rel,))
            db.execute("DELETE FROM files WHERE path = ?", (rel,))
        for rel, _p, _st, _chunks in pending:
            db.execute("DELETE FROM chunks WHERE path = ?", (rel,))
        db.executemany(
            'INSERT INTO chunks(path, start, "end", kind, symbol, text, vec, sha) '
            "VALUES (?,?,?,?,?,?,?,?)",
            [
                (
                    c["path"],
                    c["start"],
                    c["end"],
                    c["kind"],
                    c["symbol"],
                    c["text"],
                    sqlite3.Binary(vec_of(sha).astype(np.float32).tobytes()),
                    sha,
                )
                for _rel, c, sha in flat
            ],
        )
        db.executemany(
            "INSERT OR REPLACE INTO vectors(sha, vec) VALUES (?,?)",
            [
                (sha, sqlite3.Binary(vec.astype(np.float32).tobytes()))
                for (_rel, _c, sha), vec in zip(todo, fresh, strict=True)
            ],
        )
        # Keep the cache bounded by the live working set.
        db.execute("DELETE FROM vectors WHERE sha NOT IN (SELECT sha FROM chunks)")
        # A file that yields no chunks is recorded anyway: otherwise it looks
        # like drift on every check and `--if-stale` would re-read it forever.
        db.executemany(
            "INSERT OR REPLACE INTO files(path, mtime, size, sha, indexed_at) VALUES (?,?,?,?,?)",
            files_rows,
        )
        n_chunks = db.execute("SELECT count(*) FROM chunks").fetchone()[0]
        db.execute("INSERT OR REPLACE INTO meta VALUES ('model', ?)", (MODEL,))
        db.execute("INSERT OR REPLACE INTO meta VALUES ('root', ?)", (str(root),))

    print(
        json.dumps(
            {
                "root": str(root),
                "index": str(index_dir),
                "stale": not drift.clean,
                "files": {
                    "added": added,
                    "updated": updated,
                    "unchanged": unchanged,
                    "removed": len(drift.removed),
                    "total": drift.total,
                },
                "chunks": n_chunks,
                "embedded": len(todo),
                "reused": len(flat) - len(todo),
                "seconds": round(time.perf_counter() - t0, 1),
            },
            ensure_ascii=False,
        )
    )
    return 0


# ---------------------------------------------------------------- search


def _lex_tokens(q: str) -> list[str]:
    toks = [t.lower() for t in TOKEN_RE.findall(q)]
    out = []
    for t in toks:
        out.append(t)
        out.extend(part.lower() for part in re.split(r"[_./]", t) if len(part) > 2)
        out.extend(p.lower() for p in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", t) if len(p) > 2)
    return sorted(set(out))


def _grep_fallback(root: Path, query: str) -> list[str]:
    """Plain substring grep over the tree, capped: the point is a hint."""
    tokens = [t for t in _lex_tokens(query) if len(t) > 2]
    if not tokens:
        return []
    pattern = re.compile(
        "|".join(re.escape(t) for t in sorted(tokens, key=len, reverse=True)), re.IGNORECASE
    )
    hits: list[str] = []
    for path in walk(root):
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if pattern.search(line):
                hits.append(f"{path.relative_to(root)}:{number}: {line.strip()[:160]}")
                if len(hits) >= FALLBACK_MAX_LINES:
                    return hits
    return hits


def cmd_search(args):
    index_dir = Path(args.index).expanduser().resolve()
    if getattr(args, "refresh", False):
        with contextlib.suppress(Exception):
            probe_db = connect(index_dir, write=False)
            with closing(probe_db):
                probe_root = index_root(probe_db, index_dir)
            if probe_root is not None:
                build_args = argparse.Namespace(
                    root=str(probe_root),
                    index=str(index_dir),
                    force=False,
                    if_stale=True,
                    path_filter=None,
                )
                with build_lock(index_dir), contextlib.redirect_stdout(io.StringIO()):
                    _build(build_args, probe_root, index_dir)
    db = connect(index_dir, write=False)
    root = index_root(db, index_dir)
    if root is not None and not args.no_stale_check:
        drift = scan(root, known_files(db))
        if not drift.clean:
            sample = ", ".join((drift.paths or drift.removed)[:3])
            print(
                f"STALE: {drift.count} file(s) differ from the index (e.g. {sample}); "
                "run build to re-index",
                file=sys.stderr,
            )
            if args.strict:
                return 3

    rows = db.execute(
        'SELECT id, path, start, "end", kind, symbol, text, vec FROM chunks'
    ).fetchall()
    if not rows:
        print("index is empty: run build first", file=sys.stderr)
        return 1
    if args.path:
        rows = [r for r in rows if args.path in r[1]]
        if not rows:
            print(f"no chunks matching --path {args.path!r}", file=sys.stderr)
            return 1

    q = embed_texts([args.query])[0]
    mat = np.stack([np.frombuffer(r[7], dtype=np.float32) for r in rows])
    cos = mat @ q

    toks = _lex_tokens(args.query)
    scores = cos.copy()
    if toks:
        for i, r in enumerate(rows):
            hay = (r[5] + " " + r[6]).lower()
            hits = sum(1 for t in toks if t in hay)
            if hits:
                scores[i] += 0.40 * (hits / len(toks))
            if r[5] and args.query.lower() in r[5].lower():
                scores[i] += 0.35  # exact symbol match wins

    order = np.argsort(-scores)[: args.k]
    best_cos = float(cos[order[0]]) if len(order) else 0.0
    exact_symbol = any(rows[i][5] and args.query.lower() in rows[i][5].lower() for i in order)
    if best_cos < args.min_cos and not exact_symbol:
        # A weak cosine is not an answer: say so, and hand back a plain grep
        # hint instead of a confident-looking wrong file.
        print(
            f"no confident match (best cosine {best_cos:.3f} < {args.min_cos:.2f}); "
            "use grep for exact identifiers",
            file=sys.stderr,
        )
        if args.fallback_grep and root is not None and not args.json:
            for line in _grep_fallback(root, args.query):
                print(line)
        return 2

    if args.json:
        print(
            json.dumps(
                [
                    {
                        "path": rows[i][1],
                        "start": rows[i][2],
                        "end": rows[i][3],
                        "kind": rows[i][4],
                        "symbol": rows[i][5],
                        "score": round(float(scores[i]), 3),
                        "cos": round(float(cos[i]), 3),
                    }
                    for i in order
                ],
                ensure_ascii=False,
                indent=1,
            )
        )
        return 0

    total = db.execute("SELECT count(*) FROM chunks").fetchone()[0]
    print(f"{len(order)} of {total} chunks  |  {args.query}")
    for rank, i in enumerate(order, 1):
        r = rows[i]
        head = r[6].lstrip("\n").splitlines()
        sig = next((line.strip() for line in head if line.strip()), "")
        print(
            f"\n{rank}. {r[1]}:{r[2]}-{r[3]}  [{r[4]}{'/' + r[5] if r[5] else ''}]  "
            f"score {scores[i]:.3f} (cos {cos[i]:.3f})"
        )
        if sig:
            print(f"   {sig[:160]}")
        if args.snip:
            body = r[6].splitlines()
            start = 1 if sig else 0
            for line in body[start : start + args.snip]:
                print(f"   | {line.rstrip()[:160]}")
    return 0


def cmd_show(args):
    index_dir = Path(args.index).expanduser().resolve()
    m = re.match(r"^(.+?):(\d+)(?:-(\d+))?$", args.ref)
    if not m:
        print("expected path:start[-end]", file=sys.stderr)
        return 2
    path, a, b = m.group(1), int(m.group(2)), int(m.group(3) or m.group(2))
    db = connect(index_dir, write=False)
    rows = db.execute(
        "SELECT start, text FROM chunks WHERE path = ? ORDER BY start", (path,)
    ).fetchall()
    if not rows:
        print(f"not indexed: {path}", file=sys.stderr)
        return 1
    lines: dict[int, str] = {}
    for start, text in rows:
        for off, line in enumerate(text.splitlines()):
            lines.setdefault(start + off, line)
    nums = sorted(n for n in lines if a <= n <= b)
    if not nums:
        print(f"no indexed lines in {path}:{a}-{b}", file=sys.stderr)
        return 1
    for n in range(nums[0], nums[-1] + 1):
        if n in lines:
            print(f"{n:>5}  {lines[n]}")
    return 0


def cmd_stats(args):
    index_dir = Path(args.index).expanduser().resolve()
    db = connect(index_dir, write=False)
    rows = db.execute(
        "SELECT path, count(*) FROM chunks GROUP BY path ORDER BY count(*) DESC"
    ).fetchall()
    meta = dict(db.execute("SELECT k, v FROM meta").fetchall())
    root = index_root(db, index_dir)
    drift = scan(root, known_files(db)) if root is not None else None
    total = sum(c for _, c in rows)
    print(
        json.dumps(
            {
                "root": meta.get("root"),
                "model": meta.get("model"),
                "files": len(rows),
                "tracked_files": db.execute("SELECT count(*) FROM files").fetchone()[0],
                "chunks": total,
                "stale_files": None if drift is None else drift.count,
                "db_mb": round((index_dir / "index.db").stat().st_size / 1e6, 1)
                if (index_dir / "index.db").exists()
                else 0,
                "top_files": rows[:8],
            },
            ensure_ascii=False,
            indent=1,
        )
    )
    return 0


# ---------------------------------------------------------------- cli


def main(argv=None):
    here = Path(__file__).resolve()
    repo = here.parents[2]  # tools/loom-index/loomrag.py -> the project this indexes
    p = argparse.ArgumentParser(prog="loomrag", description=__doc__)
    p.add_argument(
        "--index",
        default=os.environ.get("LOOM_INDEX_DIR", str(repo / ".loom-index")),
        help="index directory",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="build or incrementally update the index")
    b.add_argument("--root", default=os.environ.get("LOOM_ROOT", str(repo)))
    b.add_argument("--force", action="store_true", help="re-embed everything")
    b.add_argument(
        "--if-stale",
        action="store_true",
        dest="if_stale",
        help="update only when the tree drifted; write nothing when clean",
    )
    b.add_argument(
        "--path-filter", default=None, help="only files whose path contains this substring"
    )
    b.set_defaults(func=cmd_build)

    s = sub.add_parser("search", help="semantic + lexical search")
    s.add_argument("query")
    s.add_argument("-k", type=int, default=8)
    s.add_argument(
        "--snip", type=int, default=3, help="snippet lines per hit (0 = signatures only)"
    )
    s.add_argument("--path", default=None, help="restrict to paths containing this substring")
    s.add_argument("--json", action="store_true")
    s.add_argument(
        "--min-cos",
        type=float,
        default=MIN_COS,
        dest="min_cos",
        help=f"refuse a query whose best cosine is below this (default {MIN_COS})",
    )
    s.add_argument(
        "--no-stale-check",
        action="store_true",
        dest="no_stale_check",
        help="skip the freshness check against the tree",
    )
    s.add_argument(
        "--strict", action="store_true", help="exit 3 when the tree drifted from the index"
    )
    s.add_argument(
        "--fallback-grep",
        action="store_true",
        dest="fallback_grep",
        help="print capped grep hits when the semantic match is not confident",
    )
    s.add_argument(
        "--refresh",
        action="store_true",
        help="incrementally rebuild stale files in the same process before searching",
    )
    s.set_defaults(func=cmd_search)

    w = sub.add_parser("show", help="print exact lines: path:start-end")
    w.add_argument("ref")
    w.set_defaults(func=cmd_show)

    st = sub.add_parser("stats", help="index summary")
    st.set_defaults(func=cmd_stats)

    args = p.parse_args(argv)
    try:
        return args.func(args)
    except (FileNotFoundError, sqlite3.OperationalError) as exc:
        print(f"loomrag: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
