"""Updater agent and registry probe: the pipeline without Docker.

The agent is pure orchestration around an injectable ``run`` seam, so these
tests script every command and assert the order, the fail-closed behaviour and
the rollback path. No Docker daemon and no network are involved.
"""

from __future__ import annotations

import base64
import json
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from loom.update.agent import Agent, AgentConfig, UpdateError, platform_arch
from loom.update.server import create_updater_app
from loom.update.state import empty_state, read_state, write_state


def manifest_json(digest: str, *, arch: str = "arm64", single: bool = False) -> str:
    """What ``docker manifest inspect -v`` prints for a platform manifest."""
    raw = base64.b64encode(
        json.dumps({"schemaVersion": 2, "config": {"digest": digest}}).encode()
    ).decode()
    entry = {
        "Ref": f"ghcr.io/acme/loom:main@{digest}",
        "Descriptor": {
            "digest": f"sha256:platform-{arch}",
            "platform": {"os": "linux", "architecture": arch},
        },
        "Raw": raw,
    }
    return json.dumps(entry if single else [entry])


Predicate = Callable[[Sequence[str]], bool]


class ScriptedRunner:
    """A ``run`` seam: match the command, return a value or raise."""

    def __init__(self, responses: list[tuple[Predicate, Any]]) -> None:
        self.responses = responses
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self, command: Sequence[str], timeout: float, env: dict[str, str] | None = None
    ) -> str:
        argv = list(command)
        self.calls.append({"argv": argv, "env": dict(env) if env is not None else None})
        for predicate, response in self.responses:
            if predicate(argv):
                if isinstance(response, Exception):
                    raise response
                if callable(response):
                    return str(response(argv))
                return str(response)
        raise AssertionError(f"unexpected command: {argv}")

    def commands(self) -> list[list[str]]:
        return [call["argv"] for call in self.calls]


def is_manifest(command: Sequence[str]) -> bool:
    return list(command[:3]) == ["docker", "manifest", "inspect"]


def is_image_inspect(command: Sequence[str]) -> bool:
    return list(command[:3]) == ["docker", "image", "inspect"]


def is_tag(command: Sequence[str]) -> bool:
    return list(command[:2]) == ["docker", "tag"]


def is_pull(command: Sequence[str]) -> bool:
    return list(command[:2]) == ["docker", "pull"]


def is_create(command: Sequence[str]) -> bool:
    return list(command[:2]) == ["docker", "create"]


def is_cp(command: Sequence[str]) -> bool:
    return list(command[:2]) == ["docker", "cp"]


def is_rm(command: Sequence[str]) -> bool:
    return list(command[:2]) == ["docker", "rm"]


def is_compose(command: Sequence[str]) -> bool:
    return list(command[:3]) == ["docker", "compose", "-p"]


def agent_config(tmp_path: Path, **overrides: Any) -> AgentConfig:
    values: dict[str, Any] = {
        "image": "ghcr.io/acme/loom:main",
        "compose_project": "loom",
        "compose_file": tmp_path / "docker-compose.yml",
        "repo_dir": tmp_path,
        "state_file": tmp_path / "update-state.json",
        "api_url": "http://api:8000",
        "health_timeout_s": 0.0,
        "poll_interval_s": 0.0,
        "pull_retries": 0,
    }
    values.update(overrides)
    return AgentConfig(**values)


class Probe:
    """A scripted health probe (one result per call)."""

    def __init__(self, results: list[bool]) -> None:
        self.results = list(results)
        self.calls = 0

    def __call__(self) -> bool:
        self.calls += 1
        return self.results.pop(0) if self.results else False


def success_runner(tmp_path: Path, *, digest: str = "sha256:new") -> ScriptedRunner:
    return ScriptedRunner(
        [
            (is_manifest, manifest_json(digest)),
            (is_image_inspect, "sha256:old"),
            (is_tag, ""),
            (is_pull, ""),
            (is_create, "container-id"),
            (is_cp, ""),
            (is_rm, ""),
            (is_compose, ""),
        ]
    )


# ---------------------------------------------------------------------------
# check: registry digest vs local image id
# ---------------------------------------------------------------------------


def test_check_reports_an_available_update(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("loom.update.agent.platform_arch", lambda: "arm64")
    runner = success_runner(tmp_path)
    result = Agent(agent_config(tmp_path), run=runner).check()

    assert result["supported"] is True
    assert result["available"] is True
    assert result["current_digest"] == "sha256:old"
    assert result["latest_digest"] == "sha256:new"
    assert result["detail"] is None


def test_check_reports_up_to_date_when_ids_match(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("loom.update.agent.platform_arch", lambda: "arm64")
    runner = ScriptedRunner(
        [
            (is_manifest, manifest_json("sha256:same")),
            (is_image_inspect, "sha256:same"),
        ]
    )
    result = Agent(agent_config(tmp_path), run=runner).check()

    assert result["available"] is False


def test_check_reports_unknown_when_the_probe_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("loom.update.agent.platform_arch", lambda: "arm64")
    runner = ScriptedRunner([(is_manifest, UpdateError("registry unreachable"))])
    result = Agent(agent_config(tmp_path), run=runner).check()

    assert result["available"] is None
    assert "registry unreachable" in str(result["detail"])


def test_check_refuses_an_unknown_architecture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("loom.update.agent.platform_arch", lambda: "riscv64")
    runner = ScriptedRunner([(is_manifest, manifest_json("sha256:new"))])
    result = Agent(agent_config(tmp_path), run=runner).check()

    assert result["available"] is None
    assert "riscv64" in str(result["detail"])


def test_check_writes_private_registry_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("loom.update.agent.platform_arch", lambda: "arm64")
    docker_dir = tmp_path / "docker"
    monkeypatch.setenv("DOCKER_CONFIG", str(docker_dir))
    runner = success_runner(tmp_path)
    config = agent_config(tmp_path, registry_user="robot", registry_token="t0ken")

    Agent(config, run=runner).check()

    document = json.loads((docker_dir / "config.json").read_text(encoding="utf-8"))
    assert document["auths"]["ghcr.io"]["auth"] == base64.b64encode(b"robot:t0ken").decode()
    assert (docker_dir / "config.json").stat().st_mode & 0o777 == 0o600


def test_check_accepts_a_single_arch_manifest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("loom.update.agent.platform_arch", lambda: "arm64")
    runner = ScriptedRunner(
        [
            (is_manifest, json.dumps({"schemaVersion": 2, "config": {"digest": "sha256:new"}})),
            (is_image_inspect, "sha256:old"),
        ]
    )
    result = Agent(agent_config(tmp_path), run=runner).check()

    assert result["available"] is True
    assert result["latest_digest"] == "sha256:new"


# ---------------------------------------------------------------------------
# apply: pull, recreate, verify, roll back
# ---------------------------------------------------------------------------


def test_apply_pulls_recreates_and_reports_done(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("loom.update.agent.platform_arch", lambda: "arm64")
    runner = success_runner(tmp_path)
    probe = Probe([True])
    config = agent_config(tmp_path)

    result = Agent(config, run=runner, probe=probe).apply()

    assert result["state"] == "done"
    assert result["started_at"]
    assert result["finished_at"]
    commands = runner.commands()
    assert ["docker", "tag", "sha256:old", "loom-rollback:previous"] in commands
    compose = [command for command in commands if is_compose(command)]
    assert len(compose) == 1
    assert compose[0][-2:] == ["api", "worker"]
    assert "--no-deps" in compose[0]
    assert str(config.repo_dir) in compose[0]
    assert compose[0].count("-f") == 1
    # The successful path never overrides the image.
    assert runner.calls[-1]["env"] is not None
    assert "LOOM_IMAGE" not in runner.calls[-1]["env"]
    assert read_state(config.state_file)["state"] == "done"


def test_apply_failed_pull_leaves_the_stack_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("loom.update.agent.platform_arch", lambda: "arm64")
    runner = ScriptedRunner(
        [
            (is_manifest, manifest_json("sha256:new")),
            (is_image_inspect, "sha256:old"),
            (is_tag, ""),
            (is_pull, UpdateError("pull denied")),
        ]
    )
    probe = Probe([True])
    config = agent_config(tmp_path)

    result = Agent(config, run=runner, probe=probe).apply()

    assert result["state"] == "failed"
    assert "pull denied" in str(result["detail"])
    assert not any(is_compose(command) for command in runner.commands())
    assert probe.calls == 0


def test_apply_rolls_back_when_the_new_container_is_unhealthy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("loom.update.agent.platform_arch", lambda: "arm64")
    runner = success_runner(tmp_path)
    probe = Probe([False, True])
    config = agent_config(tmp_path)

    result = Agent(config, run=runner, probe=probe).apply()

    assert result["state"] == "rolled_back"
    assert "previous image was restored" in str(result["detail"])
    compose = [call for call in runner.calls if is_compose(call["argv"])]
    assert len(compose) == 2
    assert compose[1]["env"] is not None
    assert compose[1]["env"]["LOOM_IMAGE"] == "loom-rollback:previous"
    assert probe.calls == 2
    # The tracked tag points at the restored build again, so the next check
    # still sees the registry image as newer.
    assert ["docker", "tag", "loom-rollback:previous", "ghcr.io/acme/loom:main"] in (
        runner.commands()
    )


def test_apply_falls_back_to_the_old_compose_file_when_extraction_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("loom.update.agent.platform_arch", lambda: "arm64")
    runner = ScriptedRunner(
        [
            (is_manifest, manifest_json("sha256:new")),
            (is_image_inspect, "sha256:old"),
            (is_tag, ""),
            (is_pull, ""),
            (is_create, UpdateError("no such file in image")),
            (is_rm, UpdateError("no such container")),
            (is_compose, ""),
        ]
    )
    config = agent_config(tmp_path)

    result = Agent(config, run=runner, probe=Probe([True])).apply()

    assert result["state"] == "done"
    compose = [command for command in runner.commands() if is_compose(command)]
    assert len(compose) == 1
    assert str(config.compose_file) in compose[0]


def test_apply_reports_a_failed_rollback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("loom.update.agent.platform_arch", lambda: "arm64")
    runner = ScriptedRunner(
        [
            (is_manifest, manifest_json("sha256:new")),
            (is_image_inspect, "sha256:old"),
            (is_tag, ""),
            (is_pull, ""),
            (is_create, "cid"),
            (is_cp, ""),
            (is_rm, ""),
            (is_compose, UpdateError("compose refused")),
        ]
    )
    config = agent_config(tmp_path)

    result = Agent(config, run=runner, probe=Probe([True])).apply()

    assert result["state"] == "failed"
    assert "rollback also failed" in str(result["detail"])


@pytest.mark.slow
def test_apply_retries_a_transient_pull(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("loom.update.agent.platform_arch", lambda: "arm64")
    attempts = {"n": 0}

    def flaky_pull(_command: Sequence[str]) -> str:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise UpdateError("transient")
        return ""

    runner = ScriptedRunner(
        [
            (is_manifest, manifest_json("sha256:new")),
            (is_image_inspect, "sha256:old"),
            (is_tag, ""),
            (is_pull, flaky_pull),
            (is_create, "cid"),
            (is_cp, ""),
            (is_rm, ""),
            (is_compose, ""),
        ]
    )
    config = agent_config(tmp_path, pull_retries=1)

    result = Agent(config, run=runner, probe=Probe([True])).apply()

    assert result["state"] == "done"
    assert attempts["n"] == 2


# ---------------------------------------------------------------------------
# state file
# ---------------------------------------------------------------------------


def test_read_state_of_a_missing_or_corrupt_file_is_idle(tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    assert read_state(missing) == empty_state()
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    assert read_state(corrupt)["state"] == "idle"
    wrong = tmp_path / "wrong.json"
    wrong.write_text(json.dumps({"state": "exploded", "detail": 3}), encoding="utf-8")
    assert read_state(wrong)["state"] == "idle"


def test_write_state_round_trips_and_drops_unknown_keys(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "state.json"
    write_state(target, {"state": "done", "detail": "ok", "secret": "nope"})

    document = read_state(target)
    assert document["state"] == "done"
    assert document["detail"] == "ok"
    assert "secret" not in document


# ---------------------------------------------------------------------------
# updater HTTP app
# ---------------------------------------------------------------------------


class FakeAgent:
    def __init__(self) -> None:
        self.checks = 0
        self.applied = 0
        self.release = threading.Event()
        self.started = threading.Event()

    def check(self) -> dict[str, Any]:
        self.checks += 1
        return {"supported": True, "available": True, "image": "img", "checked_at": "now"}

    def apply(self) -> dict[str, Any]:
        self.applied += 1
        self.started.set()
        self.release.wait(5)
        return {"state": "done"}


def test_updater_check_is_cached_until_refresh(tmp_path: Path) -> None:
    agent = FakeAgent()
    app = create_updater_app(agent_config(tmp_path), agent=agent)  # type: ignore[arg-type]
    from fastapi.testclient import TestClient

    client = TestClient(app)
    first = client.get("/check")
    second = client.get("/check")
    refreshed = client.get("/check", params={"refresh": "1"})

    assert first.status_code == second.status_code == refreshed.status_code == 200
    assert agent.checks == 2


def test_updater_apply_starts_a_background_run_and_refuses_a_second(tmp_path: Path) -> None:
    agent = FakeAgent()
    app = create_updater_app(agent_config(tmp_path), agent=agent)  # type: ignore[arg-type]
    from fastapi.testclient import TestClient

    client = TestClient(app)
    assert client.post("/apply").status_code == 202
    assert agent.started.wait(5)
    assert client.post("/apply").status_code == 409
    agent.release.set()
    deadline = time.monotonic() + 5
    while app.state.busy and time.monotonic() < deadline:
        time.sleep(0.01)
    assert app.state.busy is False


def test_updater_requires_the_shared_token(tmp_path: Path) -> None:
    app = create_updater_app(agent_config(tmp_path, token="s3cret"))
    from fastapi.testclient import TestClient

    client = TestClient(app)
    assert client.get("/status").status_code == 401
    assert client.get("/status", headers={"Authorization": "Bearer s3cret"}).status_code == 200
    assert client.get("/health").status_code == 200


def test_updater_status_reads_the_shared_file(tmp_path: Path) -> None:
    config = agent_config(tmp_path)
    write_state(config.state_file, {"state": "pulling", "detail": "тяну образ"})
    app = create_updater_app(config)
    from fastapi.testclient import TestClient

    body = TestClient(app).get("/status").json()
    assert body["state"] == "pulling"
    assert body["detail"] == "тяну образ"


def test_platform_arch_maps_common_names() -> None:
    assert platform_arch("x86_64") == "amd64"
    assert platform_arch("aarch64") == "arm64"
    assert platform_arch("arm64") == "arm64"
    with pytest.raises(UpdateError):
        platform_arch("sparc64")
