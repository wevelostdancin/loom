"""Self-healing orchestration: the strategy loop after a failed run (WP4).

Extracted from [loom/server/runner_service.py](loom/server/runner_service.py)
(T14): the loop itself belongs to the healing domain, not to the server
service. The graph stage node ([loom/app/session_graph.py](loom/app/session_graph.py)) calls
:func:`heal_with_strategies` after a failed pipeline run.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from loom.healing.interventions import Intervention
from loom.healing.strategies import (
    build_failure_context,
    describe_request,
    match_strategy,
)
from loom.runner.nextflow import PipelineRunRequest

if TYPE_CHECKING:
    from loom.app.session_graph import RunResult
    from loom.core.config import NextflowConfig

#: Max self-healing interventions per run (WP4, plan §2: «макс. 2 вмешательства»).
MAX_INTERVENTIONS_PER_RUN = 2


def heal_with_strategies(
    request: PipelineRunRequest,
    result: RunResult,
    runner_fn: Callable[..., RunResult],
    nextflow_config: NextflowConfig,
    run_id: str,
    work_dir: Path,
    interventions: list[dict],
    on_intervention: Callable[[dict], None] | None,
) -> tuple[RunResult, PipelineRunRequest, list[dict], bool]:
    """Self-healing strategy loop after a failed run (WP4, plan §2 WP4).

    At most :data:`MAX_INTERVENTIONS_PER_RUN` interventions per run: the
    first matching strategy modifies a COPY of the request (never the
    original), the run re-attaches via ``-resume`` with the modified request;
    every intervention is recorded as ``Intervention.as_dict()`` and published
    through ``on_intervention`` (SSE event kind ``intervention``, §2.6).

    Args:
        request: Original run request (not mutated).
        result: Failed run result.
        runner_fn: The single launch path (§5).
        nextflow_config: Nextflow execution settings.
        run_id: Run id of the failed run (re-runs attach to it).
        work_dir: Run work dir (source of the failure context).
        interventions: Intervention log accumulated so far (extended in place).
        on_intervention: Callback publishing one intervention record.

    Returns:
        ``(result, request, interventions, healed)`` — the last run result,
        the last (possibly healed) request, the extended intervention log and
        whether at least one intervention was applied.

    """
    current = request
    healed = False
    for _ in range(MAX_INTERVENTIONS_PER_RUN):
        if result.exit_code == 0:
            break
        failure = build_failure_context(work_dir, result.exit_code)
        strategy = match_strategy(failure)
        if strategy is None:
            break  # unrecognised failure — no automatic intervention (WP4)
        healed_request = strategy.apply(current)
        record = Intervention(
            type=strategy.intervention_type,
            strategy=strategy.name,
            before=describe_request(current),
            after=describe_request(healed_request),
        )
        interventions.append(record.as_dict())
        healed = True
        if on_intervention is not None:
            on_intervention(record.as_dict())
        result = runner_fn(
            healed_request, nextflow_config, run_id=run_id, work_dir=work_dir, resume=True
        )
        current = healed_request
    return result, current, interventions, healed
