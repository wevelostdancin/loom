"""Deterministic fixtures that carry a hidden ground truth for the eval probes.

WHY: the probes must prove the platform reaches the *right* biological answer,
not merely that it runs. Each fixture separates the data an analyst would have
(expression matrix, counts, sample sheet, tables) from the answer, which is
committed under ``truths/`` and never handed to the scripted detector. A probe
can therefore compare a detector's output with an answer the detector could not
read, and a mutated answer makes the same comparison fail.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

#: Directory holding the committed answers, one JSON document per scenario.
TRUTH_DIR = Path(__file__).with_name("truths")


def load_truth(name: str) -> dict[str, Any]:
    """Load the committed ground truth of one scenario by name.

    The loader is the only bridge between the answer and the probe; the detector
    functions in the sibling modules take data paths only, so the answer cannot
    leak into an analysis by construction.
    """
    return json.loads((TRUTH_DIR / f"{name}.json").read_text(encoding="utf-8"))
