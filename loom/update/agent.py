"""Updater agent: pull a newer image and recreate the compose services.

Runs as its own compose service (``loom update-agent``): it owns the Docker
socket and the host checkout mounted read-only (for ``.env``), so the API
process never has to kill itself. Every command goes through the injectable
``run`` seam, which lets tests script the whole pipeline without Docker.

The check compares the image id (the config digest) of the running image with
the ``linux/<arch>`` manifest the registry advertises: ``docker manifest
inspect -v`` returns the platform manifest base64-encoded, and its
``config.digest`` is exactly the local ``.Id``. Comparing ids instead of
``RepoDigests`` avoids the multi-arch trap where a pulled image records the
index digest, not the platform one.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import platform
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from loom.update.state import read_state, write_state

__all__ = ["Agent", "AgentConfig", "UpdateError", "default_runner", "platform_arch"]

#: One command: argv, timeout, optional full environment; returns stdout.
Runner = Callable[[Sequence[str], float, Mapping[str, str] | None], str]


class UpdateError(RuntimeError):
    """One updater command failed; the message is the operator-facing detail."""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def platform_arch(machine: str | None = None) -> str:
    """Map the host machine to a Docker platform architecture (linux only)."""
    value = (machine or platform.machine()).strip().lower()
    if value in {"x86_64", "amd64"}:
        return "amd64"
    if value in {"arm64", "aarch64"}:
        return "arm64"
    raise UpdateError(f"unsupported platform architecture: {value or 'unknown'}")


def default_runner(
    command: Sequence[str], timeout: float, env: Mapping[str, str] | None = None
) -> str:
    """Run one command; a non-zero exit raises :class:`UpdateError`.

    The stderr tail (or stdout when stderr is empty) becomes the message the
    operator reads in the UI, so a failed ``docker pull`` says why.
    """
    argv = list(command)
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=dict(env) if env is not None else None,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError(f"{' '.join(argv)}: {exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        tail = detail[-800:] if detail else f"exit code {completed.returncode}"
        raise UpdateError(f"{' '.join(argv)}: {tail}")
    return completed.stdout.strip()


@dataclass(frozen=True)
class AgentConfig:
    """Everything the updater needs; all paths and URLs are container-local."""

    image: str
    compose_project: str = "loom"
    compose_file: Path = Path("/app/docker-compose.yml")
    repo_dir: Path = Path("/repo")
    state_file: Path = Path("/data/update-state.json")
    api_url: str = "http://api:8000"
    #: Shared secret for the API <-> updater HTTP calls.
    token: str = ""
    #: Registry credentials for a private GHCR package; empty means the
    #: image is public or the daemon already has a usable login.
    registry_user: str = ""
    registry_token: str = ""
    health_timeout_s: float = 180.0
    poll_interval_s: float = 3.0
    command_timeout_s: float = 900.0
    pull_retries: int = 2
    #: Local tag the previous image is parked under before a pull.
    rollback_image: str = "loom-rollback:previous"


def _config_digest(manifest: dict[str, Any]) -> str:
    """The image id (config digest) declared by one platform manifest."""
    config = manifest.get("config")
    digest = config.get("digest") if isinstance(config, dict) else None
    if not isinstance(digest, str) or not digest:
        raise UpdateError("the manifest has no config digest")
    return digest


class Agent:
    """The update pipeline, with every side effect behind an injectable seam."""

    def __init__(
        self,
        config: AgentConfig,
        *,
        run: Runner = default_runner,
        probe: Callable[[], bool] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self.run = run
        self._probe = probe or self._http_health
        self._sleep = sleep
        self._state: dict[str, Any] = {}

    # -- state file ---------------------------------------------------------

    def _record(self, phase: str, **fields: Any) -> None:
        """Merge one phase into the state document and publish it atomically.

        A read-only data volume must not turn a successful update into a
        crash: the UI loses its progress line, the containers are still right.
        """
        self._state.update(fields)
        self._state["state"] = phase
        self._state["updated_at"] = _now_iso()
        with contextlib.suppress(OSError):
            write_state(self.config.state_file, self._state)

    def _finish(self, phase: str, started: str, detail: str | None) -> dict[str, Any]:
        self._record(phase, finished_at=_now_iso(), detail=detail)
        document = read_state(self.config.state_file)
        document["started_at"] = started
        return document

    # -- registry probe -----------------------------------------------------

    def _remote_image_id(self) -> str:
        """The ``config.digest`` of the platform manifest the registry serves."""
        raw = self.run(
            ["docker", "manifest", "inspect", "-v", self.config.image],
            self.config.command_timeout_s,
            None,
        )
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise UpdateError(f"docker manifest inspect returned no JSON: {exc}") from exc
        # A single-manifest repository prints the manifest itself; a
        # multi-arch one prints a list of {Descriptor, Raw} entries.
        if isinstance(payload, dict) and isinstance(payload.get("config"), dict):
            return _config_digest(payload)
        entries = payload if isinstance(payload, list) else [payload]
        arch = platform_arch()
        chosen: dict[str, Any] | None = None
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            descriptor = entry.get("Descriptor")
            if not isinstance(descriptor, dict):
                continue
            candidate = descriptor.get("platform") or {}
            if candidate.get("os") == "linux" and candidate.get("architecture") == arch:
                chosen = entry
                break
        if chosen is None and len(entries) == 1 and isinstance(entries[0], dict):
            descriptor = entries[0].get("Descriptor")
            # A repository with one manifest and no platform list is not
            # multi-arch: its only entry is the one this host would pull.
            if not isinstance(descriptor, dict) or not descriptor.get("platform"):
                chosen = entries[0]
        if chosen is None:
            raise UpdateError(f"{self.config.image} has no linux/{arch} manifest")
        encoded = chosen.get("Raw")
        if not isinstance(encoded, str) or not encoded:
            raise UpdateError("docker manifest inspect returned no raw manifest")
        try:
            manifest = json.loads(base64.b64decode(encoded))
        except ValueError as exc:
            raise UpdateError(f"cannot decode the platform manifest: {exc}") from exc
        if not isinstance(manifest, dict):
            raise UpdateError("the platform manifest is not an object")
        return _config_digest(manifest)

    def _local_image_id(self) -> str:
        raw = self.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", self.config.image],
            self.config.command_timeout_s,
            None,
        )
        image_id = raw.strip()
        if not image_id:
            raise UpdateError(f"the local image {self.config.image} has no id")
        return image_id

    def _registry_host(self) -> str:
        """The registry host of the tracked image (``ghcr.io`` for loom)."""
        first = self.config.image.split("/", 1)[0]
        if "." in first or ":" in first or first == "localhost":
            return first
        return "docker.io"

    def _prepare_registry_auth(self) -> None:
        """Write the configured registry token into a private docker config.

        The updater runs in its own container: the host's ``docker login``
        (and its credential helper) is not visible here, so a private GHCR
        package needs the token from the environment. The file is written
        before both the manifest probe and the pull, because both go to the
        registry with the daemon's client credentials.
        """
        if not self.config.registry_token:
            return
        user = self.config.registry_user or "x-access-token"
        encoded = base64.b64encode(f"{user}:{self.config.registry_token}".encode()).decode()
        directory = Path(os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker")
        try:
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / "config.json"
            target.write_text(
                json.dumps({"auths": {self._registry_host(): {"auth": encoded}}}),
                encoding="utf-8",
            )
            os.chmod(target, 0o600)
        except OSError as exc:
            raise UpdateError(f"cannot write the registry credentials: {exc}") from exc

    def check(self) -> dict[str, Any]:
        """Compare the local image id with the registry manifest (read-only)."""
        checked_at = _now_iso()
        base: dict[str, Any] = {
            "supported": True,
            "image": self.config.image,
            "current_digest": None,
            "latest_digest": None,
            "checked_at": checked_at,
            "reason": None,
            "detail": None,
        }
        try:
            self._prepare_registry_auth()
            latest = self._remote_image_id()
            current = self._local_image_id()
        except UpdateError as exc:
            return {**base, "available": None, "detail": str(exc)}
        return {
            **base,
            "available": current != latest,
            "current_digest": current,
            "latest_digest": latest,
        }

    # -- apply pipeline -----------------------------------------------------

    def _pull(self) -> None:
        last: UpdateError | None = None
        for attempt in range(self.config.pull_retries + 1):
            try:
                self.run(
                    ["docker", "pull", self.config.image],
                    self.config.command_timeout_s,
                    None,
                )
                return
            except UpdateError as exc:
                last = exc
                if attempt < self.config.pull_retries:
                    self._sleep(min(2**attempt, 5))
        if last is not None:
            raise last

    def _compose_from_image(self) -> Path:
        """Extract the new image's compose file, so a compose change lands too.

        The running updater was started from the old image; using its own
        ``/app/docker-compose.yml`` would recreate the stack with stale service
        definitions. A failure to extract falls back to that file instead of
        aborting an otherwise valid pull.
        """
        name = f"loom-compose-{os.getpid()}-{int(time.time())}"
        handle, raw_path = tempfile.mkstemp(prefix="loom-compose-", suffix=".yml")
        os.close(handle)
        temporary = Path(raw_path)
        try:
            self.run(
                ["docker", "create", "--name", name, self.config.image],
                self.config.command_timeout_s,
                None,
            )
            self.run(
                ["docker", "cp", f"{name}:/app/docker-compose.yml", str(temporary)],
                self.config.command_timeout_s,
                None,
            )
            return temporary
        except UpdateError:
            temporary.unlink(missing_ok=True)
            return self.config.compose_file
        finally:
            with contextlib.suppress(UpdateError):
                self.run(
                    ["docker", "rm", "-f", name],
                    self.config.command_timeout_s,
                    None,
                )

    def _compose_up(self, compose_file: Path, image_override: str | None = None) -> None:
        environment = dict(os.environ)
        if image_override is not None:
            # Compose interpolates ${LOOM_IMAGE:-…}; the shell environment wins
            # over .env, which is exactly what a rollback needs.
            environment["LOOM_IMAGE"] = image_override
        self.run(
            [
                "docker",
                "compose",
                "-p",
                self.config.compose_project,
                "--project-directory",
                str(self.config.repo_dir),
                "-f",
                str(compose_file),
                "up",
                "-d",
                "--no-deps",
                "api",
                "worker",
            ],
            self.config.command_timeout_s,
            environment,
        )

    def _wait_healthy(self) -> bool:
        deadline = time.monotonic() + max(self.config.health_timeout_s, 0.0)
        while True:
            if self._probe():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._sleep(min(self.config.poll_interval_s, remaining))

    def _http_health(self) -> bool:
        try:
            response = httpx.get(f"{self.config.api_url}/health", timeout=5.0)
        except Exception:  # a probe failure is a "not yet", never a crash
            return False
        return response.status_code == 200

    def _rollback(self, compose_file: Path | None) -> bool:
        target = compose_file or self.config.compose_file
        try:
            self._compose_up(target, image_override=self.config.rollback_image)
        except UpdateError:
            return False
        if not self._wait_healthy():
            return False
        # Point the tracked tag back at the running build: the pulled image
        # stays on disk by id, while the next check must compare the *running*
        # build with the registry again (otherwise a rolled-back deployment
        # would claim to be up to date).
        with contextlib.suppress(UpdateError):
            self.run(
                ["docker", "tag", self.config.rollback_image, self.config.image],
                self.config.command_timeout_s,
                None,
            )
        return True

    def apply(self) -> dict[str, Any]:
        """Pull, recreate, verify; roll back when the new stack does not answer.

        A failure before the recreate leaves the running stack untouched and
        reports ``failed``. A failure after it (unhealthy container, compose
        error) restores the previous image and reports ``rolled_back``.
        """
        started = _now_iso()
        self._state = {"state": "pulling", "started_at": started}
        self._record("pulling")
        compose: Path | None = None
        restarted = False
        try:
            self._prepare_registry_auth()
            previous = self._local_image_id()
            self._record("pulling", previous_digest=previous)
            self.run(
                ["docker", "tag", previous, self.config.rollback_image],
                self.config.command_timeout_s,
                None,
            )
            target = self._remote_image_id()
            self._record("pulling", target_digest=target)
            self._pull()
            self._record("restarting")
            compose = self._compose_from_image()
            restarted = True
            self._compose_up(compose)
            self._record("verifying")
            if not self._wait_healthy():
                raise UpdateError(
                    f"the new container did not answer /health in {self.config.health_timeout_s:.0f} s"
                )
        except UpdateError as exc:
            rolled_back = self._rollback(compose) if restarted else False
            detail = str(exc)
            if rolled_back:
                detail += "; the previous image was restored"
            elif restarted:
                detail += "; the rollback also failed — run docker compose up on the host"
            return self._finish("rolled_back" if rolled_back else "failed", started, detail)
        finally:
            if compose is not None:
                compose.unlink(missing_ok=True)
        return self._finish("done", started, None)
