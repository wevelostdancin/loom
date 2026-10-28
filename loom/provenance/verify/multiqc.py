"""MultiQC metric extraction for routine verification (docs/pilot.md, D7).

MultiQC writes two shapes of JSON:

- legacy: a list of `{sample: {metric: value}}` rows;
- modern: `{module: {sample: {metric: value}}}`, and a real
  `multiqc_data.json` also carries marker keys plus the per-module blocks
  under `report_saved_raw_data` / `report_general_stats_data`.

`parse_multiqc` normalises both to `{sample: {metric: float}}` so rules do
not care which MultiQC version produced the report. Only finite numbers
survive: strings, booleans and nulls are not measurements.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

__all__ = ["load_multiqc", "parse_multiqc"]

Metrics = dict[str, dict[str, float]]

#: Keys that mark a full `multiqc_data.json` document.
_DOCUMENT_KEYS = frozenset(
    {
        "config_analysis_dir",
        "multiqc_version",
        "report_data_sources",
        "report_general_stats_data",
        "report_general_stats_headers",
        "report_modules",
        "report_plot_data",
        "report_saved_raw_data",
    }
)

#: Keys inside a full document that hold the actual metrics.
_METRIC_KEYS = ("report_general_stats_data", "report_saved_raw_data")


def load_multiqc(path: str | Path) -> Metrics:
    """Read a MultiQC JSON file and return `{sample: {metric: float}}`."""
    with Path(path).open(encoding="utf-8") as handle:
        return parse_multiqc(json.load(handle))


def parse_multiqc(payload: Any) -> Metrics:
    """Normalise a decoded MultiQC payload to `{sample: {metric: float}}`.

    Later modules override earlier ones for the same sample and metric; this
    matches the order MultiQC itself merges its report data.
    """
    metrics: Metrics = {}
    _merge(metrics, payload)
    return metrics


def _merge(metrics: Metrics, payload: Any) -> None:
    if isinstance(payload, list):
        for row in payload:
            _merge_block(metrics, row)
        return
    if not isinstance(payload, Mapping):
        raise ValueError(f"unsupported MultiQC payload: {type(payload).__name__}")
    if not _DOCUMENT_KEYS.isdisjoint(payload):
        for key in _METRIC_KEYS:
            if key in payload:
                _merge(metrics, payload[key])
        return
    if _is_module_map(payload):
        for block in payload.values():
            _merge_block(metrics, block)
        return
    _merge_block(metrics, payload)


def _merge_block(metrics: Metrics, block: Any) -> None:
    if not isinstance(block, Mapping):
        raise ValueError(f"unsupported MultiQC sample block: {type(block).__name__}")
    for sample, values in block.items():
        if not isinstance(sample, str) or not isinstance(values, Mapping):
            continue
        bucket = metrics.setdefault(sample, {})
        for metric, raw in values.items():
            number = _as_float(raw)
            if number is not None:
                bucket[str(metric)] = number


def _is_module_map(payload: Mapping[str, Any]) -> bool:
    """True for `{module: {sample: {metric: value}}}` (modern schema)."""
    blocks = list(payload.values())
    if not blocks or not all(isinstance(block, Mapping) for block in blocks):
        return False
    return all(
        not block or all(isinstance(inner, Mapping) for inner in block.values()) for block in blocks
    )


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None
