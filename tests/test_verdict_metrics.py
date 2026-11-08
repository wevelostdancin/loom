"""Verdict metrics: the v4 column, its migration and the API shape.

The inspector draws a bullet chart per metric, so the metrics are durable
data now, not only a line in the Markdown report. These tests pin the parts
that a migration or a JSON encoder can silently break.
"""

from __future__ import annotations

import json
import sqlite3

from loom.provenance.finalize import _metrics_json
from loom.provenance.verdict import MetricResult, Verdict, VerdictResult
from loom.server.store import SessionStore
from loom.server.web_ui import _verdict


def test_a_v3_database_gains_the_metrics_column(tmp_path) -> None:
    """A database written before v4 must gain verdicts.metrics on open."""
    path = str(tmp_path / "loom.db")
    store = SessionStore(path)
    try:
        store.create_session("s1", source="interactive")
        store.save_verdict("s1", "reproduced", "{}", 0)
    finally:
        store.close()
    # Simulate the release that had no metrics column.
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE verdicts DROP COLUMN metrics")
        conn.execute("UPDATE schema_version SET version = 3 WHERE id = 1")
        conn.commit()

    reopened = SessionStore(path)
    try:
        with reopened.locked() as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(verdicts)")}
        assert "metrics" in columns
        # A row written before the column existed reads as NULL, never as [].
        row = reopened.get_latest_verdict("s1")
        assert row is not None and row["metrics"] is None
    finally:
        reopened.close()


def test_saved_metrics_are_decoded_for_the_api(tmp_path) -> None:
    store = SessionStore(str(tmp_path / "loom.db"))
    metrics = [
        {
            "name": "overlap_de_genes",
            "value": 0.94,
            "threshold": 0.85,
            "passed": True,
            "direction": "min",
        }
    ]
    try:
        store.create_session("s1", source="interactive")
        store.save_verdict("s1", "reproduced", "{}", 1, metrics_json=json.dumps(metrics))

        decoded = _verdict(store, "s1")

        assert decoded is not None
        assert decoded["metrics"] == metrics
        assert decoded["interventions_count"] == 1
    finally:
        store.close()


def test_a_non_finite_metric_is_stored_as_null() -> None:
    """NaN cannot be encoded as JSON: it must not reach the response body."""
    result = VerdictResult(
        verdict=Verdict.REPRODUCED,
        metrics=(
            MetricResult(
                name="log2fc_correlation", value=float("nan"), threshold=0.85, passed=False
            ),
        ),
        interventions_count=0,
    )

    rows = json.loads(_metrics_json(result) or "[]")

    assert rows[0]["value"] is None
    assert rows[0]["threshold"] == 0.85


def test_a_non_finite_threshold_is_stored_as_null() -> None:
    """A fabricated 0.0 threshold would draw a tick nobody declared."""
    result = VerdictResult(
        verdict=Verdict.REPRODUCED,
        metrics=(
            MetricResult(
                name="duplication_rate",
                value=0.02,
                threshold=float("nan"),
                passed=False,
            ),
        ),
        interventions_count=0,
    )

    rows = json.loads(_metrics_json(result) or "[]")

    assert rows[0]["value"] == 0.02
    assert rows[0]["threshold"] is None
