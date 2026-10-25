"""Extract metric inputs from the files a pipeline actually produced.

Shared by the agent graph (live sessions) and by paper reproduction (CLI
driver), so both paths agree on what ``outputs`` means:

* the first column of a TSV expected output is the label set
  (``de_genes`` / ``taxa_genus``);
* a ``log2fc``-like column becomes a ``gene → float`` mapping;
* a genus/taxon column becomes a sorted genus list.

The output key is the expected-output name with a ``_table``/``_report``
suffix stripped (``de_genes_table`` → ``de_genes``), matching the metric keys
in :mod:`loom.provenance.verdict`. Missing or malformed files are logged and
skipped — the verdict treats an absent entry as "not computable", never as a
pass.
"""

from __future__ import annotations

import csv
import json
import logging
from pathlib import Path
from typing import Any

from loom.registry.loader import PipelineSpec

logger = logging.getLogger(__name__)

#: Suffixes stripped from an expected-output name to obtain the metric key.
OUTPUT_NAME_SUFFIXES = ("_table", "_report")

#: Numeric per-label TSV columns mapped into ``outputs`` (lowercased header
#: name → metric key).
VALUE_COLUMNS = {"log2fc": "log2fc", "log2_fc": "log2fc", "logfc": "log2fc"}

#: Header columns carrying a genus label (16S taxonomy tables).
GENUS_COLUMNS = frozenset({"genus", "taxon", "taxon_name"})


def _metric_key(name: str) -> str:
    for suffix in OUTPUT_NAME_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def extract_metric_outputs(pipeline: PipelineSpec, work_dir: str | Path) -> dict[str, Any]:
    """Read the pipeline's expected TSV outputs into metric-ready values.

    Args:
        pipeline: Pipeline spec with ``expected_outputs``.
        work_dir: Run directory where the output globs are resolved.

    Returns:
        Mapping of metric key → label list (``de_genes``, ``taxa_genus``) and
        ``log2fc`` → ``{gene: float}`` when the corresponding columns exist.
    """
    outputs: dict[str, Any] = {}
    base = Path(work_dir)
    for entry in pipeline.expected_outputs:
        if entry.format == "json":
            matches = sorted(base.glob(entry.path))
            if not matches:
                logger.warning(
                    "expected output %r (%s): no JSON file produced under %s",
                    entry.name,
                    entry.path,
                    base,
                )
                continue
            try:
                payload = json.loads(matches[0].read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("expected JSON output %r not parsed: %s", entry.name, exc)
                continue
            if isinstance(payload, dict):
                for key, value in payload.items():
                    if isinstance(value, (bool, int, float, str)):
                        outputs[str(key)] = value
            continue
        if entry.format != "tsv":
            continue
        matches = sorted(base.glob(entry.path))
        if not matches:
            logger.warning(
                "expected output %r (%s): no file produced under %s",
                entry.name,
                entry.path,
                base,
            )
            continue
        if len(matches) > 1:
            # Deterministic (sorted) but loud: an ambiguous glob makes the
            # verdict depend on an arbitrary file, which is a spec bug in the
            # pipeline's expected_outputs, not something to hide.
            logger.warning(
                "expected output %r matches %d files (%s); using %s",
                entry.name,
                len(matches),
                ", ".join(path.name for path in matches[:5]),
                matches[0].name,
            )
        try:
            with matches[0].open(encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle, delimiter="\t"))
            if not rows:
                continue
            label_field = next(iter(rows[0]))
            outputs[_metric_key(entry.name)] = [
                str(row[label_field]) for row in rows if row.get(label_field)
            ]
            for column, metric_key in VALUE_COLUMNS.items():
                value_field = next(
                    (name for name in rows[0] if name.strip().lower() == column), None
                )
                if value_field is not None:
                    outputs[metric_key] = {
                        str(row[label_field]): float(row[value_field])
                        for row in rows
                        if row.get(label_field) and row.get(value_field)
                    }
            genus_field = next(
                (
                    name
                    for name in rows[0]
                    if name.strip().lower().replace(" ", "_") in GENUS_COLUMNS
                ),
                None,
            )
            if genus_field is not None:
                genera = {
                    str(row[genus_field]).strip()
                    for row in rows
                    if row.get(genus_field) and str(row[genus_field]).strip()
                }
                if genera:
                    outputs["taxa_genus"] = sorted(genera)
        except (OSError, ValueError) as exc:
            logger.warning("expected output %r not parsed: %s", entry.name, exc)
    return outputs
