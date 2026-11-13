"""Shared test fixtures: a minimal fake LLM for graph tests."""

from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

#: Environment variables that leak from the project-root ``.env`` (loaded into
#: the container via compose ``env_file``) or the compose ``environment:``
#: block into the test process. ``LoomConfig.__post_init__`` reads the
#: ``LOOM_*`` names and the LLM factory / readiness probe read the provider
#: keys, so an ambient value makes config-default and provider-detection
#: assertions non-deterministic. The autouse fixture below removes them for
#: the duration of every test (restoring the originals afterwards).
_ENV_VARS_TO_ISOLATE: tuple[str, ...] = (
    # LoomConfig.__post_init__ overrides (loom/core/config.py).
    "LOOM_PATH",
    "LOOM_DATA_PATH",
    "LOOM_TIMEOUT_SECONDS",
    "LOOM_RUN_TIMEOUT_SECONDS",
    "LOOM_LLM",
    "LOOM_LLM_MODEL",
    "LOOM_TEMPERATURE",
    "LOOM_REGISTRY_PATH",
    "LOOM_REFERENCES_PATH",
    "LOOM_DB_PATH",
    "LOOM_CUSTOM_BASE_URL",
    "LOOM_CUSTOM_API_KEY",
    "LOOM_SOURCE",
    "LOOM_ARTIFACT_ROOT",
    "LOOM_API_TOKEN",
    "LOOM_AUTH_FILE",
    "LOOM_OPEN_BROWSER",
    "LOOM_SETUP",
    "LOOM_ALLOWED_HOSTS",
    # Pilot policy (loom/core/config.py).
    "LOOM_ACTOR",
    "LOOM_DATA_ROOTS",
    "LOOM_RETENTION_DAYS",
    "LOOM_EXPLORE_REQUIRE_APPROVAL",
    "LOOM_AGENT_DISK_BUDGET_MB",
    "LOOM_AGENT_DOWNLOAD_LIMIT_MB",
    "LOOM_PILOT_ADMISSION",
    "LOOM_SANDBOX",
    "LOOM_SANDBOX_ALLOW_SHELL",
    "LOOM_SANDBOX_MEMORY_MB",
    "LOOM_PREFLIGHT_QC",
    "LOOM_DEPLOY",
    "LOOM_DRAIN_TIMEOUT_S",
    "LOOM_BACKUPS_DIR",
    # Agent tool-output budget (loom/core/config.py).
    "LOOM_AGENT_CONTEXT_TOKENS",
    # Agent approval timeout (loom/core/config.py): a leaked value would expire
    # gates in unrelated tests.
    "LOOM_AGENT_APPROVAL_TIMEOUT_MIN",
    # LLM factory / provider credentials (loom/llm/factory.py, server/api.py).
    "LLM_SOURCE",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OPENAI_API_BASE",
    "OPENAI_ENDPOINT",
    "AZURE_OPENAI_API_KEY",
    "AZURE_OPENAI_ENDPOINT",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "AWS_REGION",
)


@pytest.fixture(autouse=True)
def _isolate_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every test hermetic w.r.t. the ambient ``.env`` / container env.

    The project-root ``.env`` is loaded into the container (compose
    ``env_file``) and the compose ``environment:`` block sets ``LOOM_DB_PATH``
    and ``LOOM_ARTIFACT_ROOT``. ``LoomConfig`` reads those at construction
    time, so without this fixture config-default assertions fail and — worse —
    a test's ``tmp_path`` DB is silently redirected to the shared
    ``/data/loom.db`` that the live worker polls (a real LLM call → hang).
    Tests that need a variable set it explicitly via ``monkeypatch``.
    """
    for name in _ENV_VARS_TO_ISOLATE:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _reset_ready_probe_cache() -> None:
    """Forget the /ready Nextflow probe between tests.

    The cache is module-global (one process serves one deployment), so a
    version cached by one test would make the next test's 503 expectation
    pass or fail depending on test order.
    """
    from loom.server import api as api_module

    api_module._reset_ready_probe_cache()
    yield
    api_module._reset_ready_probe_cache()


@pytest.fixture(autouse=True)
def _isolate_run_paths(
    _isolate_environment: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Keep Nextflow work dirs and artefacts out of the repository checkout.

    The config defaults are deliberately relative (./loom_work, ./runs):
    without this fixture every test run leaves run directories in the
    working copy. The DB path is left alone because tests set it explicitly
    (and some intentionally use a shared file).
    """
    monkeypatch.setenv("LOOM_NEXTFLOW_WORK_DIR", str(tmp_path / "loom_work"))
    monkeypatch.setenv("LOOM_ARTIFACT_ROOT", str(tmp_path / "runs"))
    # The password file default is the developer's real ``~/.loom/auth.json``;
    # point it at tmp so a configured laptop does not change auth behaviour.
    monkeypatch.setenv("LOOM_AUTH_FILE", str(tmp_path / "auth.json"))


class FakeLLM:
    """Minimal LLM stand-in with an ``invoke(messages)`` method.

    Returns scripted responses in order; when the script is exhausted, the
    last response is repeated. Records every call for assertions.
    """

    def __init__(self, responses: list[AIMessage]):
        if not responses:
            raise ValueError("FakeLLM needs at least one response")
        self._responses = list(responses)
        self.calls: list[list] = []

    def invoke(self, messages, **kwargs) -> AIMessage:
        self.calls.append(messages)
        if len(self._responses) > 1:
            return self._responses.pop(0)
        return self._responses[0]


@pytest.fixture
def make_fake_llm():
    """Factory fixture: ``make_fake_llm([AIMessage(...), ...])``."""

    def _factory(responses: list[AIMessage]) -> FakeLLM:
        return FakeLLM(responses)

    return _factory
