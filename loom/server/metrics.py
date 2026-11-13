"""Prometheus text-format metrics (T15) — stdlib exposition, no new deps.

``prometheus_client`` is intentionally NOT a dependency (checked pyproject):
the exposition below is a tiny renderer over aggregates read at scrape time
from the durable sqlite store ([loom/server/store.py](loom/server/store.py)).

Exposed metric families:

- ``loom_sessions_total{status=...}`` — sessions per lifecycle status (§11);
- ``loom_run_duration_seconds`` (summary: ``_sum``/``_count``) — wall-clock
  run durations from the ``costs.compute_seconds`` rows (WP6);
- ``loom_session_errors_total`` — ``kind='error'`` events; LLM and graph
  failures surface as session error events (runner_service ``_execute``
  error path), so this counter includes them.
"""

from __future__ import annotations

from loom.store import SESSION_STATUSES, SessionStore

#: Content type of the Prometheus text exposition format (version 0.0.4).
METRICS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def render_metrics(store: SessionStore) -> str:
    """Render the ``/metrics`` payload in the Prometheus text format.

    Args:
        store: Durable session store (§11) to aggregate over.

    Returns:
        The full exposition body (HELP/TYPE headers + sample lines), ending
        with a newline.

    """
    snapshot = store.metrics_snapshot()
    lines = [
        "# HELP loom_sessions_total Sessions by lifecycle status.",
        # A gauge: the value goes down when sessions finish or are deleted.
        "# TYPE loom_sessions_total gauge",
    ]
    for status in sorted(SESSION_STATUSES):
        count = snapshot["sessions"].get(status, 0)
        lines.append(f'loom_sessions_total{{status="{status}"}} {count}')
    lines += [
        "# HELP loom_run_duration_seconds Wall-clock run durations (costs.compute_seconds).",
        "# TYPE loom_run_duration_seconds summary",
        f"loom_run_duration_seconds_sum {snapshot['run_duration_seconds_sum']}",
        f"loom_run_duration_seconds_count {snapshot['run_duration_count']}",
        "# HELP loom_session_errors_total Session error events (LLM/graph failures).",
        "# TYPE loom_session_errors_total counter",
        f"loom_session_errors_total {snapshot['error_events']}",
    ]
    return "\n".join(lines) + "\n"
