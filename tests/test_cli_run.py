"""`loom cleanup`: the retention sweep, exposed to the operator.

The HTTP surface already had /retention and /retention/sweep; an operator
without the server needs the same policy from a cron entry, and the policy
must be a dry run until it is explicitly confirmed.
"""

from __future__ import annotations

import json

from typer.testing import CliRunner

from loom.cli.main import app
from loom.core.config import LoomConfig
from loom.server.store import SessionStore

runner = CliRunner()


def test_cleanup_is_a_dry_run_by_default(tmp_path, monkeypatch) -> None:
    """Nothing is deleted without --confirm, and protection is reported."""
    config = LoomConfig()
    monkeypatch.setattr(config, "db_path", str(tmp_path / "loom.db"), raising=False)
    monkeypatch.setattr(config, "artifact_root", str(tmp_path / "artifacts"), raising=False)
    monkeypatch.setattr("loom.cli.main.LoomConfig", lambda: config)

    store = SessionStore(config.db_path)
    try:
        store.create_session("s-old", source="interactive")
        store.update_status("s-old", "done")
        store.set_legal_hold("s-old", True)
        # Retention is about AGE: a session created a second ago is not a
        # candidate, so the fixture backdates it instead of lowering the
        # window (which the policy refuses below one day).
        with store.write_transaction() as conn:
            conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
                ("2000-01-01T00:00:00+00:00", "s-old"),
            )
    finally:
        store.close()

    result = runner.invoke(app, ["cleanup", "--days", "1", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["dry_run"] is True
    assert payload["deleted"] == []
    assert payload["protected"] == 1
    assert payload["items"][0]["reasons"] == ["legal_hold"]


def test_cleanup_does_not_create_a_database(tmp_path, monkeypatch) -> None:
    """A dry run on a machine without a store must not leave one behind."""
    config = LoomConfig()
    monkeypatch.setattr(config, "db_path", str(tmp_path / "missing.db"), raising=False)
    monkeypatch.setattr("loom.cli.main.LoomConfig", lambda: config)

    result = runner.invoke(app, ["cleanup"])

    assert result.exit_code == 0, result.output
    assert "no database" in result.output
    assert not (tmp_path / "missing.db").exists()


def test_cleanup_rejects_a_window_below_one_day(tmp_path, monkeypatch) -> None:
    config = LoomConfig()
    monkeypatch.setattr(config, "db_path", str(tmp_path / "loom.db"), raising=False)
    monkeypatch.setattr("loom.cli.main.LoomConfig", lambda: config)

    result = runner.invoke(app, ["cleanup", "--days", "0"])

    assert result.exit_code != 0
    assert "at least 1" in result.output
