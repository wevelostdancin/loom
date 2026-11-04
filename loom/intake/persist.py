"""Persist the profile and its evidence as session artifacts (§3.1).

The artifacts are deterministic and contain no absolute paths: the same input
directory produces the same bytes, so a diff means the data changed.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from loom.explore.models import DataProfile
from loom.intake.quality import ReadQuality
from loom.intake.report import ProfileReport
from loom.provenance.artifacts import ArtifactStore

__all__ = ["METHOD", "persist_profile"]

#: Bumped whenever the artifact layout changes; stored inside both files.
METHOD = "intake-profile/1"


def _dump(payload: dict[str, Any]) -> bytes:
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return text.encode("utf-8")


def persist_profile(
    store: ArtifactStore,
    session_id: str,
    *,
    profile: DataProfile,
    report: ProfileReport,
    qualities: Sequence[ReadQuality] = (),
) -> tuple[str, str]:
    """Write profile.json and profile.evidence.json; return their keys."""
    data_dir = Path(profile.data_dir).name
    payload = profile.model_dump(mode="json")
    payload["data_dir"] = data_dir
    if isinstance(payload.get("samplesheet"), str):
        payload["samplesheet"] = Path(payload["samplesheet"]).name
    profile_key = store.put_bytes(
        session_id,
        "profile.json",
        _dump(
            {
                "method": METHOD,
                "profile": payload,
                "report": report.model_dump(mode="json"),
            }
        ),
    )

    files = [
        {
            "file": item.path.name,
            "reads": item.n_reads_sampled,
            "read_length": item.read_length,
            "mean_quality": item.mean_quality,
            "q30_fraction": item.q30_fraction,
            "gc_fraction": item.gc_fraction,
            "duplication": item.duplication_estimate,
            "adapter_hit": item.adapter_hit,
            "error": item.error,
        }
        for item in qualities
    ]
    evidence_key = store.put_bytes(
        session_id,
        "profile.evidence.json",
        _dump({"method": METHOD, "data_dir": data_dir, "files": files}),
    )
    return profile_key, evidence_key
