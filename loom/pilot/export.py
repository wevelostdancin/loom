"""Portable export package for one run.

A shared URL is convenient but not portable, and a read-only link is not a
deliverable. This module builds a zip the operator can hand to a colleague:
report, verdict, manifest, audit trail, RO-Crate and any other artifacts, plus
a checksum manifest and a README that states the run mode and its guarantees.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import zipfile
from pathlib import Path

from loom.core.config import LoomConfig
from loom.provenance.artifacts import LocalStore
from loom.server.store import SessionStore

__all__ = ["build_export"]


def _safe_name(kind: str, key: str) -> str:
    name = Path(key).name or "artifact"
    return f"artifacts/{kind}/{name}"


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
        "analysis.yaml, audit.json, ro-crate/, trace/ and artifacts/. "
        "manifest.json carries SHA-256 checksums for every file.\n"
    )


def _json_bytes(payload: object) -> bytes:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")


def build_export(
    store: SessionStore,
    artifacts: LocalStore,
    config: LoomConfig,
    session: dict,
) -> bytes:
    """Build the zip package for a session.

    Args:
        store: Durable session store (verdict, artifacts, audit).
        artifacts: Artifact store.
        config: Application config (unused, kept for future object stores).
        session: Session row.

    Returns:
        Zip file bytes.
    """
    del config
    session_id = str(session["session_id"])
    files: dict[str, bytes] = {}
    files["session.json"] = _json_bytes(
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
                "legal_hold",
                "manifest_dir",
            )
        }
    )
    if session.get("analysis_yaml"):
        files["analysis.yaml"] = str(session["analysis_yaml"]).encode("utf-8")

    verdict = store.get_latest_verdict(session_id)
    if verdict is not None:
        for key in ("thresholds",):
            raw = verdict.get(key)
            if isinstance(raw, str):
                with contextlib.suppress(json.JSONDecodeError):
                    verdict[key] = json.loads(raw)
        files["verdict.json"] = _json_bytes(verdict)

    files["audit.json"] = _json_bytes(store.list_audit(session_id=session_id, limit=1000))

    rows = store.get_artifacts(session_id)
    for row in rows:
        key = str(row["minio_key"])
        kind = str(row["kind"])
        try:
            data = artifacts.read_bytes(key)
        except (FileNotFoundError, ValueError, OSError):
            continue
        if kind == "report":
            files["report.md"] = data
        elif kind == "ro_crate":
            files["ro-crate/ro-crate-metadata.json"] = data
        elif kind == "trace":
            files["trace/trace.txt"] = data
        else:
            files[_safe_name(kind, key)] = data

    files["README.txt"] = _readme(session, len(rows)).encode("utf-8")
    checksums = {
        name: {
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }
        for name, data in files.items()
    }
    files["manifest.json"] = _json_bytes(
        {"session_id": session_id, "files": checksums, "manifest": "Loom pilot export 1"}
    )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, files[name])
    return buffer.getvalue()
