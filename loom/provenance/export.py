"""Portable export package for one run.

A shared URL is convenient but not portable, and a read-only link is not a
deliverable. This module builds a zip the operator can hand to a colleague:
report, verdict, manifest, audit trail, RO-Crate and any other artifacts, plus
the run's workspace (plots, notebooks, logs) and raw journal, a checksum
manifest and a README that states the run mode and its guarantees.

The production path writes the archive to a temporary file
(write_export_file, write_export_all_file) and streams it back, so a
multi-gigabyte workspace is never materialised in the API's memory.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import tempfile
import zipfile
from collections.abc import Iterator
from pathlib import Path

from loom.core.config import LoomConfig
from loom.provenance.artifacts import LocalStore
from loom.store import SessionStore

__all__ = [
    "workspace_files",
    "write_export_all_file",
    "write_export_file",
]

#: Files the sandbox itself writes into the workspace (HOME/TMPDIR/MPLCONFIGDIR
#: point there): they are scratch, not results, and must not pollute the panel
#: or the export zip.
_SCRATCH_NAMES = frozenset(
    {
        ".DS_Store",
        ".cache",
        ".ipynb_checkpoints",
        ".mpl",
        ".pytest_cache",
        "__pycache__",
        "tmp",
    }
)
_SCRATCH_PREFIXES = (".loom-",)

#: HOME dotfiles the sandbox writes when HOME points at the workspace root:
#: pip --user trees (.local), pip.conf with a registry token (.config), git and
#: npm credentials, shell and IPython history. They are the sandbox's own
#: state, not results, and must never reach the artifact panel or the zip.
#: Matched at the workspace root only: a nested ".config" may be a real result.
_SCRATCH_HOME_NAMES = frozenset(
    {
        ".bash_history",
        ".conda",
        ".config",
        ".git-credentials",
        ".gitconfig",
        ".ipython",
        ".jupyter",
        ".local",
        ".netrc",
        ".npmrc",
        ".python_history",
    }
)

#: Scratch subpaths, not just names: long tool output is spilled into
#: .loom/observations, and every spill is already a journal event.
_SCRATCH_PATHS = frozenset({".loom/observations"})

#: One chunk for streaming a workspace file into the zip.
_COPY_CHUNK = 1 << 20

#: Fixed member timestamp: two exports of the same run are byte-identical.
_ZIP_DATE = (2026, 1, 1, 0, 0, 0)


def _safe_name(kind: str, key: str) -> str:
    name = Path(key).name or "artifact"
    return f"artifacts/{kind}/{name}"


def _is_scratch(name: str) -> bool:
    return name in _SCRATCH_NAMES or name.startswith(_SCRATCH_PREFIXES)


def _is_scratch_path(relative: Path) -> bool:
    """True when the path itself, or any part of it, is sandbox scratch."""
    if relative.as_posix() in _SCRATCH_PATHS or any(_is_scratch(part) for part in relative.parts):
        return True
    return bool(relative.parts) and relative.parts[0] in _SCRATCH_HOME_NAMES


def _safe_session_id(session_id: str) -> str:
    """One session id usable as a path/zip component: no separators, no '..'."""
    if (
        not session_id
        or session_id in {".", ".."}
        or "/" in session_id
        or "\\" in session_id
        or "\x00" in session_id
    ):
        raise ValueError(f"unsafe session id for export: {session_id!r}")
    return session_id


def workspace_files(
    workspace: Path, *, session_root: Path | None = None
) -> Iterator[tuple[str, Path]]:
    """Every real result file in one workspace, as (relative, path).

    The walk is bounded and sorted per directory (never a full-tree sort), and
    it refuses a symlinked workspace root and files that resolve outside it.
    Only regular files are yielded: a symlink to one is followed and exported
    under its target path, while a FIFO or a device is skipped (open() would
    block). The sandbox's own scratch (.cache, .mpl, tmp, .loom-*,
    .loom/observations) is skipped: it is not a result. When session_root is
    given, the resolved root must stay inside it (the route checks the same
    containment).
    """
    if workspace.is_symlink() or not workspace.is_dir():
        return
    root = workspace.resolve()
    if session_root is not None:
        try:
            root.relative_to(session_root.resolve())
        except (OSError, ValueError):
            return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = sorted(
            name
            for name in dirnames
            if not _is_scratch_path((current / name).relative_to(root))
            and not (current / name).is_symlink()
        )
        for name in sorted(filenames):
            if _is_scratch(name):
                continue
            path = current / name
            try:
                resolved = path.resolve(strict=True)
                relative = resolved.relative_to(root)
                mode = resolved.stat().st_mode
            except (OSError, ValueError):
                continue
            # The scratch filter must hold for the resolved target too: a
            # symlink into .cache is still scratch, whatever its own name.
            if _is_scratch_path(relative) or _is_scratch_path(path.relative_to(root)):
                continue
            if not stat.S_ISREG(mode):
                continue
            yield relative.as_posix(), resolved


def _readme(session: dict, artifact_count: int) -> str:
    mode = str(session.get("mode") or "explore")
    guarantees = (
        "Authoritative reproduction: the pipeline and parameters come from an "
        "explicit analysis manifest. The verdict, when present, is authoritative."
        if mode == "reproduce"
        else "Exploratory run: no reproducibility verdict is claimed. Treat the "
        "report as an investigation, not as evidence that a published result "
        "was reproduced."
    )
    return (
        "Loom export package\n"
        "===================\n\n"
        f"session: {session.get('session_id')}\n"
        f"mode: {mode}\n"
        f"status: {session.get('status')}\n"
        f"actor: {session.get('actor')}\n"
        f"pipeline: {session.get('pipeline_name') or 'n/a'}\n"
        f"data_dir: {session.get('data_dir') or 'n/a'}\n"
        f"created: {session.get('created_at')}\n"
        f"updated: {session.get('updated_at')}\n"
        f"artifacts: {artifact_count}\n\n"
        f"{guarantees}\n\n"
        "Files: report.md (if generated), verdict.json, session.json, "
        "analysis.yaml, audit.json, ro-crate/, trace/, artifacts/, workspace/ "
        "(plots, notebooks, logs and outputs the run wrote) and "
        "journal/events.jsonl. manifest.json carries SHA-256 checksums for "
        "every file. The sandbox's own cache/tmp files are not results and are "
        "excluded.\n"
    )


def _json_bytes(payload: object) -> bytes:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")


def _add_bytes(
    archive: zipfile.ZipFile,
    name: str,
    data: bytes,
    checksums: dict[str, dict[str, object]],
) -> None:
    info = zipfile.ZipInfo(name, date_time=_ZIP_DATE)
    info.compress_type = zipfile.ZIP_DEFLATED
    archive.writestr(info, data)
    checksums[name] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


def _add_journal(
    archive: zipfile.ZipFile,
    store: SessionStore,
    session_id: str,
    checksums: dict[str, dict[str, object]],
) -> None:
    """Stream the event journal as JSONL, one bounded page at a time."""
    info = zipfile.ZipInfo("journal/events.jsonl", date_time=_ZIP_DATE)
    info.compress_type = zipfile.ZIP_DEFLATED
    digest = hashlib.sha256()
    size = 0
    with archive.open(info, "w", force_zip64=True) as target:
        after_seq = 0
        while True:
            rows, has_more = store.get_events_page(session_id, after_seq=after_seq)
            for row in rows:
                payload = row.get("payload")
                try:
                    decoded = json.loads(payload) if isinstance(payload, str) else payload
                except json.JSONDecodeError:
                    decoded = payload
                line = (
                    json.dumps(
                        {
                            "seq": row.get("seq"),
                            "kind": row.get("kind"),
                            "created_at": row.get("created_at"),
                            "payload": decoded,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                    + "\n"
                )
                data = line.encode("utf-8")
                target.write(data)
                digest.update(data)
                size += len(data)
            if not rows or not has_more:
                break
            after_seq = int(rows[-1]["seq"])
    checksums["journal/events.jsonl"] = {"sha256": digest.hexdigest(), "size": size}


def _audit_rows(store: SessionStore, session_id: str) -> list[dict]:
    """Every audit row of one session, newest first, read page by page."""
    rows: list[dict] = []
    before_id: int | None = None
    while True:
        page = store.list_audit(session_id=session_id, limit=1000, before_id=before_id)
        rows.extend(page)
        if len(page) < 1000:
            return rows
        before_id = int(page[-1]["id"])


def _staging_dir(archive: zipfile.ZipFile) -> str | None:
    """The archive's own directory, where a staged file can spill safely."""
    name = getattr(archive.fp, "name", None)
    return str(Path(name).parent) if isinstance(name, str) else None


def _add_path(
    archive: zipfile.ZipFile,
    name: str,
    path: Path,
    checksums: dict[str, dict[str, object]],
) -> None:
    """Stream one file into the archive while hashing it (bounded memory).

    The bytes are staged in a spooled temporary file first: a read error
    halfway must not leave a truncated member in the zip that no manifest
    entry describes. The member is created only once the whole file is read.
    """
    digest = hashlib.sha256()
    size = 0
    # Stage next to the archive, not in TMPDIR: the data root is sized for run
    # data while /tmp may be a small tmpfs, and a large file spills there.
    with (
        path.open("rb") as source,
        tempfile.SpooledTemporaryFile(max_size=_COPY_CHUNK, dir=_staging_dir(archive)) as staged,
    ):
        while True:
            chunk = source.read(_COPY_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            staged.write(chunk)
            size += len(chunk)
        staged.seek(0)
        info = zipfile.ZipInfo(name, date_time=_ZIP_DATE)
        info.compress_type = zipfile.ZIP_DEFLATED
        with archive.open(info, "w", force_zip64=True) as target:
            while True:
                chunk = staged.read(_COPY_CHUNK)
                if not chunk:
                    break
                target.write(chunk)
    checksums[name] = {"sha256": digest.hexdigest(), "size": size}


def _write_export(
    archive: zipfile.ZipFile,
    store: SessionStore,
    artifacts: LocalStore,
    session: dict,
) -> int:
    """Write one session package into archive; return the artifact count."""
    session_id = _safe_session_id(str(session["session_id"]))
    checksums: dict[str, dict[str, object]] = {}
    written: set[str] = set()

    def add_bytes(name: str, data: bytes) -> None:
        if name in written:
            return
        written.add(name)
        _add_bytes(archive, name, data, checksums)

    add_bytes(
        "session.json",
        _json_bytes(
            {
                key: session.get(key)
                for key in (
                    "session_id",
                    "mode",
                    "status",
                    "actor",
                    "pipeline_name",
                    "data_dir",
                    "task_text",
                    "created_at",
                    "updated_at",
                    "manifest_dir",
                )
            }
        ),
    )
    if session.get("analysis_yaml"):
        add_bytes("analysis.yaml", str(session["analysis_yaml"]).encode("utf-8"))

    verdict = store.get_latest_verdict(session_id)
    if verdict is not None:
        for key in ("thresholds",):
            raw = verdict.get(key)
            if isinstance(raw, str):
                with contextlib.suppress(json.JSONDecodeError):
                    verdict[key] = json.loads(raw)
        add_bytes("verdict.json", _json_bytes(verdict))

    add_bytes("audit.json", _json_bytes(_audit_rows(store, session_id)))

    rows = store.get_artifacts(session_id)
    for row in rows:
        key = str(row["minio_key"])
        kind = str(row["kind"])
        if kind == "report":
            name = "report.md"
        elif kind == "ro_crate":
            name = "ro-crate/ro-crate-metadata.json"
        elif kind == "trace":
            name = "trace/trace.txt"
        else:
            name = _safe_name(kind, key)
        if name in written:
            continue
        local = artifacts.local_path(key)
        try:
            if local is not None and local.is_file():
                _add_path(archive, name, local, checksums)
                written.add(name)
            else:
                add_bytes(name, artifacts.read_bytes(key))
        except (FileNotFoundError, ValueError, OSError):
            continue

    # The run's actual results live in the workspace, not in the artifact
    # table: plots, notebooks, logs and outputs.
    session_root = artifacts.local_path(session_id)
    workspace = artifacts.local_path(f"{session_id}/workspace")
    if workspace is not None:
        for relative, path in workspace_files(workspace, session_root=session_root):
            name = f"workspace/{relative}"
            if name in written:
                continue
            try:
                written.add(name)
                _add_path(archive, name, path, checksums)
            except (OSError, ValueError):
                # A file whose name is not valid UTF-8 cannot be a zip member.
                written.discard(name)
                continue

    if "journal/events.jsonl" not in written:
        written.add("journal/events.jsonl")
        _add_journal(archive, store, session_id, checksums)
    add_bytes("README.txt", _readme(session, len(rows)).encode("utf-8"))
    add_bytes(
        "manifest.json",
        _json_bytes(
            {
                "session_id": session_id,
                "files": checksums,
                "manifest": "Loom pilot export 1",
            }
        ),
    )
    return len(rows)


def write_export_file(
    store: SessionStore,
    artifacts: LocalStore,
    config: LoomConfig,
    session: dict,
    target: Path,
) -> Path:
    """Write one session package to target; return the path.

    The archive is written directly to disk, so a workspace file larger than
    RAM is streamed through one chunk at a time.
    """
    del config
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
        _write_export(archive, store, artifacts, session)
    return target


def write_export_all_file(
    store: SessionStore,
    artifacts: LocalStore,
    config: LoomConfig,
    sessions: list[dict],
    target: Path,
    dir: Path | None = None,
) -> Path:
    """Write every session package into one zip without holding them in RAM.

    Each nested session zip is built in a temporary file and copied into the
    outer archive as STORED (it is already deflated), then removed.

    The inner scratch directory lives under ``<artifact_root>/tmp`` by default
    (``dir`` overrides it), next to the archive and on the volume sized for run
    data: a container TMPDIR may be a small or read-only tmpfs, and a nested
    package is a whole session's workspace. The API layer needs no change —
    the default is derived from the config it already passes.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    scratch_root = Path(config.artifact_root) / "tmp" if dir is None else Path(dir)
    scratch_root.mkdir(parents=True, exist_ok=True)
    index: list[dict[str, object]] = []
    with (
        tempfile.TemporaryDirectory(prefix="loom-export-", dir=scratch_root) as scratch,
        zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive,
    ):
        for session in sessions:
            session_id = str(session.get("session_id") or "")
            if not session_id:
                continue
            try:
                session_id = _safe_session_id(session_id)
                inner = Path(scratch) / f"{session_id}.zip"
                write_export_file(store, artifacts, config, session, inner)
            except Exception as exc:  # one broken session, not the whole batch
                # index.json has a per-session error for exactly this: a zip
                # that needs ZIP64, an unencodable name, a sqlite failure in
                # one package must not sink every other session's export.
                index.append({"session_id": session_id, "error": str(exc)})
                continue
            info = zipfile.ZipInfo(f"sessions/{session_id}.zip", date_time=_ZIP_DATE)
            info.compress_type = zipfile.ZIP_STORED
            with inner.open("rb") as source, archive.open(info, "w", force_zip64=True) as dest:
                while True:
                    chunk = source.read(_COPY_CHUNK)
                    if not chunk:
                        break
                    dest.write(chunk)
            index.append(
                {
                    "session_id": session_id,
                    "status": session.get("status"),
                    "mode": session.get("mode"),
                    "task_text": session.get("task_text"),
                    "created_at": session.get("created_at"),
                    "bytes": inner.stat().st_size,
                }
            )
        _add_bytes(
            archive,
            "index.json",
            _json_bytes({"export": "Loom all-sessions", "sessions": index, "count": len(index)}),
            {},
        )
        _add_bytes(
            archive,
            "README.txt",
            (
                b"Loom all-sessions export\n"
                b"========================\n\n"
                b"Each sessions/<id>.zip is the same package the session page downloads: "
                b"report, verdict, audit, artifacts, workspace (plots, logs, outputs) and "
                b"the journal. index.json lists what is inside.\n"
            ),
            {},
        )
    return target
