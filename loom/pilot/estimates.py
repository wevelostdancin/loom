"""Pipeline runtime estimate from this deployment's own history.

No fabricated numbers: with no comparable runs the answer is "unavailable",
not a guess. The range is min/max of completed wall clocks and the midpoint is
the median.
"""

from __future__ import annotations

import statistics

from loom.server.store import SessionStore

__all__ = ["estimate_pipeline"]


def estimate_pipeline(store: SessionStore, pipeline_name: str) -> dict:
    """Return a historical wall-clock range for one pipeline."""
    samples = sorted(store.estimate_for_pipeline(pipeline_name))
    if not samples:
        return {
            "pipeline": pipeline_name,
            "available": False,
            "samples": 0,
            "seconds_min": None,
            "seconds_max": None,
            "seconds_median": None,
            "source": "no_comparable_runs",
            "note": "First run of this pipeline on this deployment: no estimate is available.",
        }
    return {
        "pipeline": pipeline_name,
        "available": True,
        "samples": len(samples),
        "seconds_min": round(samples[0], 1),
        "seconds_max": round(samples[-1], 1),
        "seconds_median": round(statistics.median(samples), 1),
        "source": "historical_runs",
        "note": (
            "Range of completed runs of this pipeline on this deployment; "
            "not a promise for different data."
        ),
    }
