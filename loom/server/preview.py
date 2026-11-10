"""JSON previews for the file viewers (spec: docs/skills-uploads-spec.md §B).

Every reader is capped by bytes, lines, rows and cells, so a multi-gigabyte
upload costs about the same as a tiny one; ``truncated`` says when a cap cut
the payload. Structures get a server-side orthographic projection (fixed
rotation, normalised to [-1, 1]) so the SVG viewer needs no 3D library and two
views of the same file are identical.

Only the standard library is used: no numpy, no structure toolkit.
"""

from __future__ import annotations

import csv
import io
import math
from pathlib import Path
from typing import Any

from loom.core.config import LoomConfig
from loom.server.uploads import binary_note, detect_kind, resolve_upload

__all__ = ["preview_file"]

#: Payload caps (spec §B): what the viewer can draw, not what the file holds.
TABLE_ROWS = 200
TABLE_COLUMNS = 50
CELL_CHARS = 200
VCF_ROWS = 200
VCF_META = 200
STRUCTURE_POINTS = 20000
FASTA_RECORDS = 20
SEQUENCE_HEAD = 120
TEXT_BYTES = 16 * 1024

#: One text preview never reads more than this: a table's head is small.
_HEAD_BYTES = 1024 * 1024
#: Fixed view of a structure: yaw 30°, then pitch 20°.
_YAW = math.radians(30.0)
_PITCH = math.radians(20.0)

_THREE_TO_ONE = {
    "ALA": "A",
    "ARG": "R",
    "ASN": "N",
    "ASP": "D",
    "CYS": "C",
    "GLN": "Q",
    "GLU": "E",
    "GLY": "G",
    "HIS": "H",
    "ILE": "I",
    "LEU": "L",
    "LYS": "K",
    "MET": "M",
    "PHE": "F",
    "PRO": "P",
    "SER": "S",
    "THR": "T",
    "TRP": "W",
    "TYR": "Y",
    "VAL": "V",
    "MSE": "M",
    "SEC": "U",
    "PYL": "O",
    "ASX": "B",
    "GLX": "Z",
    "UNK": "X",
}
_WATER = frozenset({"DOD", "HOH", "WAT"})


def preview_file(
    config: LoomConfig, *, session_id: str, name: str, limit: int = 200
) -> dict[str, Any]:
    """Parse the head of one uploaded file into a viewer payload."""
    path = resolve_upload(config, session_id=session_id, name=name)
    kind = detect_kind(path)
    payload: dict[str, Any] = {
        "kind": kind,
        "name": path.name,
        "size": path.stat().st_size,
        "truncated": False,
    }
    if kind == "table":
        data, truncated = _table(path, limit)
        payload["table"] = data
    elif kind == "vcf":
        data, truncated = _vcf(path, limit)
        payload["vcf"] = data
    elif kind == "structure":
        data, truncated = _structure(path)
        payload["structure"] = data
    elif kind == "fasta":
        data, truncated = _fasta(path)
        payload["fasta"] = data
    elif kind == "text":
        data, truncated = _text(path)
        payload["text"] = data
    else:
        payload["note"] = binary_note(path)
        truncated = False
    payload["truncated"] = truncated
    return payload


def _read_head(path: Path, max_bytes: int) -> bytes:
    with path.open("rb") as handle:
        return handle.read(max_bytes)


def _decode(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _head_text(path: Path, max_bytes: int = _HEAD_BYTES) -> tuple[str, bool]:
    """Whole lines of the head; ``True`` when the byte budget cut the file."""
    raw = _read_head(path, max_bytes)
    cut = path.stat().st_size > len(raw)
    if cut:
        newline = raw.rfind(b"\n")
        if newline >= 0:
            raw = raw[: newline + 1]
    return _decode(raw), cut


def _delimiter(name: str, first_line: str) -> str:
    suffix = Path(name.lower()).suffix
    if suffix in {".tsv", ".tab"}:
        return "\t"
    if suffix == ".csv":
        return ","
    if suffix == ".psv":
        return "|"
    for candidate in (",", "\t", ";", "|"):
        if candidate in first_line:
            return candidate
    return ","


def _cells(row: list[str]) -> tuple[list[str], bool]:
    visible = row[:TABLE_COLUMNS]
    cut = len(row) > TABLE_COLUMNS or any(len(value) > CELL_CHARS for value in visible)
    return [value[:CELL_CHARS] for value in visible], cut


def _table(path: Path, limit: int) -> tuple[dict[str, Any], bool]:
    rows_cap = max(1, min(limit, TABLE_ROWS))
    text, truncated = _head_text(path)
    first_line = text.splitlines()[0] if text else ""
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=_delimiter(path.name, first_line))
    columns: list[str] = []
    rows: list[list[str]] = []
    header_seen = False
    for row in reader:
        if not row:
            continue
        if not header_seen:
            columns, cut = _cells(row)
            truncated = truncated or cut
            header_seen = True
            continue
        if len(rows) >= rows_cap:
            truncated = True
            break
        cells, cut = _cells(row)
        truncated = truncated or cut
        rows.append(cells)
    return {"columns": columns, "rows": rows}, truncated


def _vcf(path: Path, limit: int) -> tuple[dict[str, Any], bool]:
    rows_cap = max(1, min(limit, VCF_ROWS))
    text, truncated = _head_text(path)
    meta: list[str] = []
    columns: list[str] = []
    rows: list[list[str]] = []
    for line in text.splitlines():
        if line.startswith("##"):
            if len(meta) < VCF_META:
                meta.append(line)
            else:
                truncated = True
            continue
        if line.startswith("#"):
            columns = line.lstrip("#").split("\t")
            continue
        if not line.strip():
            continue
        if len(rows) >= rows_cap:
            truncated = True
            break
        rows.append(line.split("\t"))
    return {"meta": meta, "columns": columns, "rows": rows}, truncated


def _fasta(path: Path) -> tuple[dict[str, Any], bool]:
    records: list[dict[str, Any]] = []
    truncated = False
    current: dict[str, Any] | None = None
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if line.startswith(">"):
                if len(records) >= FASTA_RECORDS:
                    truncated = True
                    break
                header = line[1:].strip()
                identifier, _, description = header.partition(" ")
                current = {
                    "id": identifier,
                    "description": description.strip(),
                    "length": 0,
                    "sequence_head": "",
                }
                records.append(current)
                continue
            if current is None:
                continue
            sequence = line.strip()
            if not sequence:
                continue
            current["length"] += len(sequence)
            head = current["sequence_head"]
            if len(head) < SEQUENCE_HEAD:
                current["sequence_head"] = head + sequence[: SEQUENCE_HEAD - len(head)]
    return {"records": records}, truncated


def _text(path: Path) -> tuple[dict[str, Any], bool]:
    raw = _read_head(path, TEXT_BYTES)
    return {"content": _decode(raw)}, path.stat().st_size > len(raw)


def _structure(path: Path) -> tuple[dict[str, Any], bool]:
    head = _decode(_read_head(path, 4096))
    if "_atom_site." in head or head.lstrip().startswith("data_"):
        return _mmcif(path)
    return _pdb(path)


def _pdb(path: Path) -> tuple[dict[str, Any], bool]:
    atoms = 0
    residues: set[tuple[str, str]] = set()
    chains: list[str] = []
    points: list[tuple[float, float, float]] = []
    sequence: list[str] = []
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            record = line[:6]
            if record not in {"ATOM  ", "HETATM"}:
                continue
            atoms += 1
            chain = line[21:22].strip() or "?"
            if chain not in chains:
                chains.append(chain)
            key = (chain, line[22:27].strip())
            if key not in residues:
                residues.add(key)
                residue = line[17:20].strip()
                if record == "ATOM  " and residue not in _WATER:
                    sequence.append(_THREE_TO_ONE.get(residue, "X"))
            if len(points) < STRUCTURE_POINTS:
                try:
                    points.append((float(line[30:38]), float(line[38:46]), float(line[46:54])))
                except ValueError:
                    continue
    payload: dict[str, Any] = {
        "format": "pdb",
        "atoms": atoms,
        "residues": len(residues),
        "chains": chains,
        "points": _project(points),
    }
    if sequence:
        payload["sequence"] = "".join(sequence)
    return payload, atoms > len(points)


def _mmcif(path: Path) -> tuple[dict[str, Any], bool]:
    columns: dict[str, int] = {}
    atoms = 0
    residues: set[tuple[str, str, str]] = set()
    chains: list[str] = []
    points: list[tuple[float, float, float]] = []
    sequence: list[str] = []
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            line = raw.strip()
            if not line:
                continue
            if line.startswith("_"):
                if line.startswith("_atom_site."):
                    columns.setdefault(line.split()[0][len("_atom_site.") :], len(columns))
                continue
            if line == "loop_" or line.startswith("#"):
                if columns and atoms:
                    break
                columns.clear()
                continue
            if not columns:
                continue
            fields = line.split()
            if fields[0] not in {"ATOM", "HETATM"}:
                continue
            atoms += 1
            chain = _field(fields, columns, "label_asym_id", "auth_asym_id") or "?"
            if chain not in chains:
                chains.append(chain)
            residue = _field(fields, columns, "label_comp_id", "auth_comp_id") or "?"
            seq_id = _field(fields, columns, "label_seq_id", "auth_seq_id") or "."
            key = (chain, seq_id, residue)
            if key not in residues:
                residues.add(key)
                if fields[0] == "ATOM" and residue not in _WATER:
                    sequence.append(_THREE_TO_ONE.get(residue, "X"))
            if len(points) < STRUCTURE_POINTS:
                try:
                    points.append(
                        (
                            float(_field(fields, columns, "Cartn_x") or ""),
                            float(_field(fields, columns, "Cartn_y") or ""),
                            float(_field(fields, columns, "Cartn_z") or ""),
                        )
                    )
                except ValueError:
                    continue
    payload: dict[str, Any] = {
        "format": "mmcif",
        "atoms": atoms,
        "residues": len(residues),
        "chains": chains,
        "points": _project(points),
    }
    if sequence:
        payload["sequence"] = "".join(sequence)
    return payload, atoms > len(points)


def _field(fields: list[str], columns: dict[str, int], *names: str) -> str | None:
    for name in names:
        index = columns.get(name)
        if index is not None and index < len(fields):
            return fields[index]
    return None


def _project(points: list[tuple[float, float, float]]) -> list[list[float]]:
    """Orthographic projection of the atom cloud, normalised to [-1, 1].

    The cloud is centred on its centroid, rotated by a fixed yaw and pitch and
    then scaled by its largest extent; the third coordinate carries the
    normalised depth so the viewer can shade nearer atoms brighter.
    """
    if not points:
        return []
    centre_x = sum(point[0] for point in points) / len(points)
    centre_y = sum(point[1] for point in points) / len(points)
    centre_z = sum(point[2] for point in points) / len(points)
    cos_yaw, sin_yaw = math.cos(_YAW), math.sin(_YAW)
    cos_pitch, sin_pitch = math.cos(_PITCH), math.sin(_PITCH)
    rotated: list[tuple[float, float, float]] = []
    for x, y, z in points:
        dx, dy, dz = x - centre_x, y - centre_y, z - centre_z
        x1 = dx * cos_yaw + dz * sin_yaw
        z1 = -dx * sin_yaw + dz * cos_yaw
        y2 = dy * cos_pitch - z1 * sin_pitch
        z2 = dy * sin_pitch + z1 * cos_pitch
        rotated.append((x1, y2, z2))
    scale = max((abs(value) for point in rotated for value in point), default=0.0)
    if scale <= 0:
        scale = 1.0
    return [[round(value / scale, 4) for value in point] for point in rotated]
