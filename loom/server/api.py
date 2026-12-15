# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
"""FastAPI application — HTTP API (tech-spec §9.3; Этап 0 scaffold + WP2 wiring).

Working endpoints: ``/health``, ``/ready``, ``/pipelines``, ``POST /sessions``
(durable sqlite SessionStore, §11 + queue enqueue), ``POST /sessions/{id}/task``
(real graph execution via
[loom/server/runner_service.py](loom/server/runner_service.py)), ``GET .../pending``
and HITL ``approve``/``reject`` (resume from checkpoint, §4).
Working provenance: ``GET .../report`` — real Markdown report from the
artifact store (WP5, §12/§14.2); ``GET .../cost`` — real cost aggregate from
the ``costs`` table (WP6, §11). Working batch (WP7, §9.1): ``POST /batch``
creates one session per analysis.yaml (batch_id container, priority 10),
``GET /batch/{id}`` aggregates statuses, ``GET /batch/{id}/items`` lists the
elements, ``POST /batch/{id}/cancel`` cancels the unfinished ones (running —
via Nextflow SIGTERM). The queue worker that drains the batch lives in
[loom/queue/worker.py](loom/queue/worker.py) and is started by ``loom serve``.
Scaffold endpoint: SSE streaming (heartbeat stub — WP3).

Error policy: unknown session/batch → 404; invalid request body → 422
(FastAPI); HITL type mismatch / nothing pending → 409.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import ipaddress
import json
import logging
import os
import statistics
import subprocess
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
import yaml
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.middleware.gzip import GZipMiddleware

from loom import __version__
from loom.agent import goals
from loom.agent.skills_service import SkillError, SkillsService
from loom.core.config import LoomConfig
from loom.core.hitl import interaction_type_of
from loom.corpus import topics as corpus_topics
from loom.corpus.models import ENTITY_MODELS
from loom.corpus.promote import (
    PromoteError,
    PromoteNotFound,
    PromoteStateError,
    approve_proposal,
    get_proposal,
    list_proposals,
)
from loom.corpus.service import list_entities
from loom.corpus.store import SqliteCorpusStore
from loom.events import format_sse
from loom.explore.models import (
    DataProfile,
    Decision,
    ReferenceChoice,
    Verification,
)
from loom.intake.roots import validate_analysis_inputs, validate_data_dir
from loom.llm.cost import detect_provider
from loom.llm.settings import LlmSettings, load_llm_settings, mask_key, save_llm_settings
from loom.provenance.artifacts import ArtifactStore, LocalStore
from loom.provenance.report_sections import render_explore_report, render_research_report
from loom.queue.batch import (
    batch_items as list_batch_items,
)
from loom.queue.batch import (
    batch_summary,
    cancel_batch,
    create_batch,
)
from loom.queue.worker import INTERACTIVE_PRIORITY
from loom.registry.catalog import normalize_pipeline_name, search_catalog
from loom.registry.enums import AnalysisType
from loom.registry.index import PipelineSummary, RegistryIndex
from loom.registry.loader import AnalysisSpec, PipelineSpec
from loom.registry.on_demand import (
    PipelineStateError,
    approve_pipeline,
    promote_pipeline,
    promotion_readiness,
    request_pipeline,
)
from loom.runner.nextflow import check_nextflow
from loom.server.auth import (
    AuthState,
    RateLimiter,
    auth_configured,
    request_is_loopback,
    verify_login_cookie,
)
from loom.server.metrics import METRICS_CONTENT_TYPE, render_metrics
from loom.server.runner_service import STEERABLE_STATUSES, SessionRunnerService, _agent_mode_of
from loom.server.skill_models import (
    SkillCreateRequest,
    SkillDetail,
    SkillListResponse,
    SkillToggleRequest,
    SkillUpdateRequest,
    SkillView,
)
from loom.server.skills_api import build_skills_router
from loom.server.system import build_system_router
from loom.server.uploads_api import build_uploads_router
from loom.server.web_ui import (
    LOGIN_COOKIE,
    MAX_SEQ,
    SESSION_COOKIE,
    build_private_router,
    build_public_router,
    install_spa,
    tokens_equal,
    verify_cookie,
)
from loom.store import AuditJournalError, SessionStore
from loom.update.state import read_state

__all__ = ["create_app", "is_loopback_host", "require_secure_bind"]

logger = logging.getLogger(__name__)

#: Hostnames that always resolve to the local machine (empty = all interfaces
#: on some servers, but uvicorn rejects it, so it is not accepted here).
_LOOPBACK_NAMES = frozenset({"localhost", "::1", "[::1]"})


def is_loopback_host(host: str) -> bool:
    """Return whether ``host`` binds to the loopback interface only.

    Accepts ``localhost``, ``::1`` and any ``127.0.0.0/8`` address. An empty
    or unparseable value (a hostname, ``0.0.0.0``, ``::``) is treated as
    **not** loopback — unknown hosts fail closed.

    Args:
        host: Bind host as passed to ``uvicorn.run``.

    Returns:
        ``True`` only for a loopback bind.

    """
    normalized = (host or "").strip().lower()
    if normalized in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(normalized.strip("[]")).is_loopback
    except ValueError:
        return False


#: Minimum acceptable API token length; anything shorter is guessable.
_MIN_API_TOKEN_LENGTH = 24


def _is_usable_token(token: str) -> bool:
    """Whether ``token`` is a real secret, not a copied placeholder."""
    stripped = token.strip()
    return len(stripped) >= _MIN_API_TOKEN_LENGTH and not stripped.startswith("change-me")


def require_secure_bind(host: str, config: LoomConfig) -> None:
    """Refuse an unauthenticated non-loopback bind (post-review hardening, P0-1).

    The agent executes LLM-generated Python in the server process and the API
    accepts arbitrary ``analysis_yaml``, so an open public bind is remote code
    execution. The rule is fail-closed: a non-loopback bind needs
    ``LOOM_API_TOKEN`` or a configured password file (``loom set-password``);
    a trusted-network deployment can opt out explicitly with
    ``LOOM_ALLOW_INSECURE_BIND=1`` (logged as a warning).

    Args:
        host: Bind host.
        config: Loom configuration carrying ``api_token`` / ``auth_file`` /
            ``allow_insecure_bind``.

    Raises:
        ValueError: Non-loopback bind without authentication and without the
            opt-out.

    """
    if is_loopback_host(host):
        return
    if config.api_token:
        if _is_usable_token(config.api_token):
            return
        raise ValueError(
            "LOOM_API_TOKEN looks like a placeholder (shorter than 24 characters "
            "or the 'change-me' value copied from .env.example): generate a real "
            "secret, e.g. `openssl rand -hex 32`"
        )
    # Spec §3.2: a password session satisfies the gate, so a bearer token is
    # no longer mandatory for a network bind.
    if auth_configured(config.auth_file):
        return
    # First-run setup (``LOOM_SETUP=1``) is the Docker Desktop path: the browser
    # creates the account, so a non-loopback bind must be possible before one
    # exists. The port is unauthenticated until that happens (the auth
    # dependency answers 401 to credential-less network callers in this mode),
    # and completing the setup window is the operator's responsibility.
    if config.setup_allowed:
        logger.warning(
            "serving the API on non-loopback host %r with first-run setup enabled: "
            "the port is unauthenticated until the first account is created; "
            "open the web UI and finish the setup before exposing it",
            host,
        )
        return
    if config.allow_insecure_bind:
        logger.warning(
            "serving the API on non-loopback host %r WITHOUT a bearer token "
            "(LOOM_ALLOW_INSECURE_BIND=1): anyone who can reach this port can "
            "run code through the agent",
            host,
        )
        return
    raise ValueError(
        f"refusing to bind the API to {host!r} without authentication: set "
        "LOOM_API_TOKEN (<secret>), set a web password (`loom set-password`) "
        "or, for a trusted network only, LOOM_ALLOW_INSECURE_BIND=1"
    )


#: Request id of the in-flight HTTP request (T15): generated per request (or
#: taken from the incoming ``X-Request-ID`` header), echoed in the response
#: header and attached to every log record emitted while the request runs.
request_id_var: ContextVar[str] = ContextVar("request_id", default="")


class JsonFormatter(logging.Formatter):
    """One-JSON-object-per-line log formatter (T15).

    Emits ``timestamp`` / ``level`` / ``logger`` / ``message`` /
    ``request_id`` (empty string outside a request) plus ``exc_info`` text
    when the record carries an exception.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload: dict = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": request_id_var.get(""),
        }
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_json_logging() -> None:
    """Install the JSON formatter on the root logger (T15, idempotent).

    Called by ``loom serve`` / ``loom worker``; tests keep the default
    logging configuration. Uvicorn's own loggers do not propagate to the
    root, so access logs stay in uvicorn's format.
    """
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)


# Provider → env variable holding the API key (config check only, §9.3 /ready:
# the provider API itself is NOT pinged — too expensive for a readiness probe).
#: Provider -> pip extra's importable module. The key alone is not enough:
#: a missing langchain-* package only fails on the first LLM call.
_LLM_PACKAGES: dict[str, str] = {
    "OpenAI": "langchain_openai",
    "AzureOpenAI": "langchain_openai",
    "Anthropic": "langchain_anthropic",
    "Gemini": "langchain_openai",
    "Groq": "langchain_openai",
    "Bedrock": "langchain_aws",
    "Ollama": "langchain_ollama",
    "Custom": "langchain_openai",
}


_LLM_ENV_VARS: dict[str, str] = {
    "OpenAI": "OPENAI_API_KEY",
    "AzureOpenAI": "AZURE_OPENAI_API_KEY",
    "Anthropic": "ANTHROPIC_API_KEY",
    "Gemini": "GEMINI_API_KEY",
    "Groq": "GROQ_API_KEY",
    "Bedrock": "AWS_REGION",  # credentials via AWS chain; region as a proxy
    "Ollama": "",  # local server, no key needed
    "Custom": "",  # key comes from LoomConfig.api_key / base_url
}


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class HealthResponse(BaseModel):
    """Liveness payload — always 200.

    ``version`` lets the browser settings panel show which build it talks to
    without a second (authenticated) request.
    """

    status: str = "ok"
    version: str = __version__


class ReadyResponse(BaseModel):
    """Readiness payload (§2.5 fail-fast)."""

    status: str
    nextflow: str | None = None
    llm: str
    sqlite: str
    minio: str = "not_configured"  # TODO: MinIO health check — Этап 1


class VersionResponse(BaseModel):
    """What this deployment runs (spec §2.1); no secrets."""

    version: str
    commit: str | None = None
    started_at: str
    #: "native" (a git checkout) or "docker" (the container cannot self-update).
    deploy: str


class DrainResponse(BaseModel):
    """``POST /system/drain``: maintenance is on and active work was drained."""

    draining: bool
    #: Sessions still running when the timeout expired; they were cancelled.
    active_sessions: int


class UpdateCheckResponse(BaseModel):
    """``GET /system/update``: can this deployment update, and is there news.

    ``supported`` is false for a native checkout (the host runs ``loom
    update``) and when no updater service is configured; ``available`` is
    null when the probe itself failed (unknown is never reported as "no").
    """

    supported: bool
    available: bool | None = None
    image: str | None = None
    current_digest: str | None = None
    latest_digest: str | None = None
    checked_at: str | None = None
    reason: str | None = None
    detail: str | None = None


class UpdateStartResponse(BaseModel):
    """``POST /system/update``: maintenance is on and the updater accepted."""

    started: bool
    draining: bool
    active_sessions: int
    detail: str | None = None


class UpdateStatusResponse(BaseModel):
    """``GET /system/update/status``: the updater's shared state file."""

    state: Literal[
        "idle", "pulling", "restarting", "verifying", "done", "failed", "rolled_back"
    ] = "idle"
    started_at: str | None = None
    finished_at: str | None = None
    updated_at: str | None = None
    detail: str | None = None
    target_digest: str | None = None
    previous_digest: str | None = None


class PipelineListResponse(BaseModel):
    """Registry listing: all valid pipelines + collected loader errors.

    The pipeline list is exposed under ``entries`` (checklist gate 4) — the
    same name as :meth:`loom.registry.index.RegistryIndex.entries`, so the
    response mirrors the registry API instead of inventing a parallel key.
    Unlike the registry's ``entries()``, this listing includes optional
    and draft manifests so the UI can manage them.
    """

    entries: list[dict]
    errors: list[dict]


class PipelineCatalogItem(BaseModel):
    """One nf-core pipeline in the discovery index."""

    name: str
    slug: str
    description: str
    latest_version: str
    analysis_type: str
    input_types: list[str]
    reference_required: bool
    installed: bool


class PipelineCatalogResponse(BaseModel):
    """Discovery results; never an automatic selection."""

    entries: list[PipelineCatalogItem]


class PipelineRequestModel(BaseModel):
    """Body of POST /pipelines/requests (on-demand nf-core draft)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    revision: str | None = Field(default=None, max_length=80)
    analysis_type: AnalysisType | None = None
    description: str | None = Field(default=None, max_length=2000)
    input_types: list[str] | None = None
    reference_required: bool | None = None
    organism_scope: list[str] | None = Field(default=None, max_length=20)


class PipelineRequestResponse(BaseModel):
    """Created draft plus the checks the operator must review."""

    entry: dict
    checks: dict[str, str]
    warnings: list[str]


class PipelinePromoteRequest(BaseModel):
    """Optional body of POST /pipelines/{name}/promote."""

    model_config = ConfigDict(extra="forbid")

    #: Promote a manifest the readiness check flags (no thresholds, glob
    #: outputs). Recorded in the audit journal; never the default.
    acknowledge_unverified: bool = False


class PipelineEstimateResponse(BaseModel):
    """Historical runtime range for one pipeline (GET /pipelines/{name}/estimate)."""

    pipeline: str
    #: False when no finished run has recorded compute time yet (a clean
    #: install, or a pipeline that never ran).
    available: bool
    samples: int
    seconds_min: float | None = None
    seconds_max: float | None = None
    seconds_median: float | None = None
    #: Where the numbers come from; a future estimator adds its own value.
    source: str
    note: str
    version: str
    #: The manifest's declared resources (cpus / memory_gb), or None.
    resources: dict[str, int] | None = None


class PipelineMutationResponse(BaseModel):
    """Updated registry entry after approve/promote."""

    entry: dict


class SessionCreated(BaseModel):
    session_id: str


class TaskRequest(BaseModel):
    """Task submission: natural-language text or a full analysis.yaml.

    mode is the pilot trust contract, not a UI hint: reproduce requires an
    explicit pipeline in analysis.yaml and may carry an authoritative verdict;
    explore is explicitly non-authoritative, and the selector pipeline is
    confirmed by a human before compute is spent.
    """

    model_config = ConfigDict(extra="forbid")

    task_text: str | None = None
    analysis_yaml: str | None = None
    mode: Literal["reproduce", "explore"] = "explore"
    #: How the agent runs the task (docs/agent-auto.md §4): auto runs to the
    #: end, explore keeps the human in front of the pipeline choice. Omitted
    #: keeps the deployment default.
    agent_mode: Literal["auto", "explore"] | None = None
    #: Folder picked from a configured data root (never a free-form host path).
    data_dir: str | None = None

    @model_validator(mode="after")
    def _one_of(self) -> TaskRequest:
        if self.task_text is None and self.analysis_yaml is None:
            raise ValueError("either 'task_text' or 'analysis_yaml' must be provided")
        return self


class TaskAccepted(BaseModel):
    status: str = "accepted"


class ContinueRequest(BaseModel):
    """One follow-up turn of an agent conversation."""

    model_config = ConfigDict(extra="forbid")

    task_text: str


class PauseResponse(BaseModel):
    """The drive stops at the next step boundary (spec §1.2)."""

    status: str = "pausing"


class SteerRequest(BaseModel):
    """One operator message queued for the next step boundary (spec §1.2)."""

    model_config = ConfigDict(extra="forbid")

    text: str


class SteerResponse(BaseModel):
    """The message is queued: it becomes a user turn at the next step."""

    queued: bool = True


class HitlToggleRequest(BaseModel):
    """Mid-session HITL preset switch (spec §3.2): ask per step or not."""

    model_config = ConfigDict(extra="forbid")

    profile: Literal["smart", "manual"]


class HitlToggleResponse(BaseModel):
    """The session after the switch: the run mode plus its HITL preset."""

    session_id: str
    agent_mode: str
    hitl_profile: str


class RewindResponse(BaseModel):
    """The conversation rewound to the last user turn; the drive re-runs."""

    status: str = "running"


class GoalRequest(BaseModel):
    """Body of POST /sessions/{id}/goal: the objective to pursue (Task 6a)."""

    model_config = ConfigDict(extra="forbid")

    objective: str = Field(min_length=1, max_length=2000)


class GoalView(BaseModel):
    """One goal as the API reports it (the goal_state fact, spec §2.4)."""

    id: str
    objective: str
    phase: str
    rounds: int
    max_rounds: int


class GoalCloseResponse(BaseModel):
    """POST /sessions/{id}/goal/close: the goal is done, the driver stops."""

    phase: str = "complete"


class TodoItemView(BaseModel):
    text: str
    status: str


class TodosResponse(BaseModel):
    """GET /sessions/{id}/todos: the todo_state fact projection."""

    items: list[TodoItemView]


class LlmSettingsRequest(BaseModel):
    """Provider override from the settings dialog (saved beside the database).

    `api_key` is write-only: `None` or an empty string keeps the stored key, so
    the dialog can save the other fields without the secret ever leaving the
    server.
    """

    model_config = ConfigDict(extra="forbid")

    source: str | None = None
    model: str | None = None
    base_url: str | None = None
    api_key: str | None = None


def _llm_settings_view(config: LoomConfig) -> dict[str, Any]:
    """Effective provider of this deployment, with the key masked.

    The stored override wins over the environment, exactly like
    :func:`loom.llm.factory.get_llm` resolves it, so the dialog shows what the
    next session will actually use.
    """
    from loom.llm.factory import ALLOWED_SOURCES

    stored = load_llm_settings(config)
    source = (stored.source if stored else None) or config.source or ""
    model = (stored.model if stored else None) or config.llm or ""
    base_url = (stored.base_url if stored else None) or config.base_url or ""
    api_key = (stored.api_key if stored else None) or config.api_key or ""
    return {
        "source": source,
        "model": model,
        "base_url": base_url,
        "api_key_set": bool(api_key),
        "api_key_hint": mask_key(api_key),
        "providers": sorted(ALLOWED_SOURCES),
    }


def _validated_llm_settings(config: LoomConfig, request: LlmSettingsRequest) -> LlmSettings:
    """Merge a request over the stored override and validate it.

    Raises:
        HTTPException: 422 for an unknown provider, a non-http base URL or an
            empty model.
    """
    from loom.llm.factory import ALLOWED_SOURCES

    stored = load_llm_settings(config)

    def pick(value: str | None, fallback: str | None) -> str | None:
        text = (value or "").strip()
        return text or fallback

    source = pick(request.source, (stored.source if stored else None) or config.source)
    if source is not None and source not in ALLOWED_SOURCES:
        raise HTTPException(
            status_code=422,
            detail=f"unknown provider {source!r}: expected one of {sorted(ALLOWED_SOURCES)}",
        )
    base_url = pick(request.base_url, stored.base_url if stored else None)
    if base_url is not None and not base_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=422, detail="base_url must start with http:// or https://")
    model = pick(request.model, (stored.model if stored else None) or config.llm)
    if model is None:
        raise HTTPException(status_code=422, detail="model must not be empty")
    api_key = pick(request.api_key, stored.api_key if stored else None)
    return LlmSettings(source=source, model=model, base_url=base_url, api_key=api_key)


class ApproveRequest(BaseModel):
    """HITL approve payload (§4): what is being approved."""

    model_config = ConfigDict(extra="forbid")

    type: str
    content: dict = {}


class RejectRequest(BaseModel):
    """HITL reject payload (§4): the comment becomes a HumanMessage."""

    model_config = ConfigDict(extra="forbid")

    type: str
    comment: str


class ResumeResponse(BaseModel):
    """Graph resumed from the checkpoint."""

    status: str = "resumed"


class RunActionResponse(BaseModel):
    """One explicit operator action on a run (spec section 4.10)."""

    run_id: str
    state: str
    verification: str
    exit_code: int | None = None


class ProviderCost(BaseModel):
    """Per-provider token aggregate (WP6, §11 ``costs`` table)."""

    llm_provider: str
    input_tokens: int
    output_tokens: int
    calls: int


class CostResponse(BaseModel):
    """Session token-usage aggregate (WP6, plan §2 WP6).

    Tokens and call counts only — no USD is computed for any provider.
    """

    session_id: str
    by_provider: list[ProviderCost]
    total_compute_seconds: float


class DecisionEntry(BaseModel):
    """One row of the agent journal (docs/agent-auto.md §8)."""

    seq: int
    created_at: str | None = None
    kind: str
    tool: str | None = None
    action: str
    inputs_hash: str | None = None
    rationale: str = ""
    cost_usd: float = 0.0
    outcome: str
    artifacts: list[str] = Field(default_factory=list)
    skill: str | None = None


class ObservationsResponse(BaseModel):
    """Session observations: the aggregates and the journal behind them."""

    session_id: str
    aggregates: dict[str, Any]
    decisions: list[DecisionEntry]


class BatchCreateRequest(BaseModel):
    """Batch submission (§9.1): a list of raw analysis.yaml payloads."""

    model_config = ConfigDict(extra="forbid")

    analysis_yamls: list[str] = Field(min_length=1, max_length=1000)


class BatchCreated(BaseModel):
    """Batch accepted: container id + one session per analysis.yaml (§9.1)."""

    batch_id: str
    session_ids: list[str]


class BatchStatusResponse(BaseModel):
    """Batch aggregate (§9.1): counts per lifecycle status."""

    batch_id: str
    total: int
    counts: dict[str, int]


class BatchItemModel(BaseModel):
    """One batch element: its session and current status (§9.1)."""

    session_id: str
    status: str


class BatchItemsResponse(BaseModel):
    """Batch elements in submission order (§9.1)."""

    batch_id: str
    items: list[BatchItemModel]


class BatchCancelResponse(BaseModel):
    """Batch cancel result (§9.1): how many elements were cancelled."""

    batch_id: str
    cancelled: int


class TopicCreateRequest(BaseModel):
    """Create a research topic (spec §4.1): its title and the question it asks."""

    title: str = Field(min_length=1, max_length=200)
    question: str = ""


class TopicView(BaseModel):
    """One research topic."""

    id: str
    title: str
    question: str
    created_at: str


class TopicCounts(BaseModel):
    """Accumulated corpus of a topic by kind (spec §4.1 home counters)."""

    papers: int = 0
    claims: int = 0
    algorithms: int = 0
    hypotheses: int = 0


class TopicSummary(TopicView):
    """A topic with its counters, as the Explore home lists it."""

    counts: TopicCounts


class TopicListResponse(BaseModel):
    """Every topic, oldest first."""

    topics: list[TopicSummary]


class SessionTopicRequest(BaseModel):
    """Attach a session to a research topic."""

    topic_id: str = Field(min_length=1)


class SessionTopicView(BaseModel):
    """The session→topic link that was stored."""

    session_id: str
    topic_id: str


class CorpusEntityView(BaseModel):
    """One corpus entity as the API returns it."""

    id: str
    kind: str
    topic_id: str | None = None
    session_id: str | None = None
    created_at: str
    payload: dict[str, Any]


class TopicEntitiesResponse(BaseModel):
    """The accumulated corpus of one topic."""

    topic_id: str
    entities: list[CorpusEntityView]


class SessionEntitiesResponse(BaseModel):
    """The corpus one session attached: the session panel's research memory."""

    session_id: str
    entities: list[CorpusEntityView]


class PromotionView(BaseModel):
    """One promotion proposal as the approval queue shows it."""

    proposal_id: str
    algorithm_id: str
    session_id: str | None = None
    target: str
    status: str
    name: str
    target_path: str
    created_at: str
    approved_at: str | None = None
    approved_by: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class PromotionListResponse(BaseModel):
    """Pending promotions of one session (the human decision queue)."""

    items: list[PromotionView]


class PromoteApproveResponse(BaseModel):
    """The file a human approval created, and the chain it certifies (spec §11)."""

    proposal_id: str
    status: str
    target: str
    target_path: str
    provenance: dict[str, Any]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _llm_config_status(config: LoomConfig) -> str:
    """Check that the LLM provider key is present in the environment.

    Returns ``"ok"`` or ``"missing_env:<VAR>"``. Never contacts the provider.
    """
    source = config.source
    if source is None:
        # Single source of truth for model-name detection (llm/cost.py, T7.1).
        source = detect_provider(config.llm)
        if source == "Ollama" and config.base_url and not config.llm.startswith("gpt-oss"):
            # detect_provider has no base_url context: an unknown model with an
            # explicit base_url is served as "Custom" (mirrors llm/factory.py).
            source = "Custom"
    env_var = _LLM_ENV_VARS.get(source, "")
    if env_var and not os.getenv(env_var):
        if source == "AzureOpenAI" and os.getenv("OPENAI_API_KEY"):
            return "ok"  # legacy OPENAI_* fallback accepted by llm/factory.py (T7.2)
        return f"missing_env:{env_var}"
    package = _LLM_PACKAGES.get(source)
    if package is not None and importlib.util.find_spec(package) is None:
        # The key is set but the provider client was never installed: the
        # first LLM call would raise ImportError mid-session. Fail readiness.
        return f"missing_package:{package}"
    return "ok"


def _sqlite_status(config: LoomConfig) -> str:
    """Check the sqlite queue database is reachable and writable (§2.5 /ready).

    Returns ``"ok"`` or a short error string. Never raises: a readiness probe
    must report a failure, not crash on it. ``":memory:"`` (tests) is always
    reachable.
    """
    db_path = config.db_path
    if db_path == ":memory:":
        return "ok"
    path = Path(db_path)
    parent = path.parent if str(path.parent) else Path(".")
    try:
        if not parent.is_dir():
            return f"missing_dir:{parent}"
        if path.exists():
            if not os.access(path, os.R_OK | os.W_OK):
                return f"not_writable:{path}"
        elif not os.access(parent, os.W_OK):
            return f"not_writable:{parent}"
    except OSError as exc:
        return f"error:{exc}"
    return "ok"


def _get_registry(app: FastAPI) -> RegistryIndex:
    """Lazily build the RegistryIndex on first use (app.state cache)."""
    registry = getattr(app.state, "registry", None)
    if registry is None:
        registry = RegistryIndex(app.state.config.registry_path)
        app.state.registry = registry
    return registry


def _invalidate_registry(app: FastAPI) -> None:
    """Drop the cached index after a manifest mutation (next request rebuilds)."""
    app.state.registry = None


def _pipeline_entry(spec: PipelineSpec) -> dict:
    """Serialize one pipeline spec through the shared summary projection."""
    return PipelineSummary.from_spec(spec).model_dump(mode="json")


def _installed_nfcore_slugs(registry: RegistryIndex) -> set[str]:
    """Slugs already present in the registry (including local variants)."""
    installed: set[str] = set()
    for spec in registry.all_specs():
        installed.add(spec.name)
        project = spec.nextflow.pipeline
        if project.startswith("nf-core/"):
            with contextlib.suppress(ValueError):
                installed.add(normalize_pipeline_name(project))
    return installed


def _get_session(app: FastAPI, session_id: str) -> dict:
    """Fetch a session from the durable store or raise 404."""
    session = app.state.store.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"unknown session: {session_id}")
    return session


def _parse_analysis_yaml(text: str) -> AnalysisSpec:
    """Parse an analysis.yaml payload; raise 422 on invalid input."""
    try:
        return AnalysisSpec.model_validate(yaml.safe_load(text))
    except (yaml.YAMLError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail=f"invalid analysis_yaml: {exc}") from exc


def _validated_data_dir(config: LoomConfig, value: str | None) -> str | None:
    """Validate a picked data folder, turning the policy error into a 422."""
    try:
        return validate_data_dir(config, value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _validate_expected_files(analysis: AnalysisSpec, base_dir: str) -> None:
    """Reject a reproduce manifest whose expected files are not in the folder.

    The data picker selects the manifest folder; resolving here turns a
    missing file into an immediate 422 instead of a late provenance failure.
    """
    if analysis.expected_results is None:
        return
    for field in ("de_genes", "log2fc", "taxa_genus"):
        value = getattr(analysis.expected_results, field)
        if not value:
            continue
        path = Path(value)
        if not path.is_absolute():
            path = Path(base_dir) / path
        if not path.is_file():
            raise HTTPException(
                status_code=422,
                detail=f"expected_results.{field} is not in the selected folder: {path}",
            )


def _validated_reproduce_manifest(config: LoomConfig, text: str) -> AnalysisSpec:
    """A reproduce run must carry an explicit pipeline and allowed inputs."""
    analysis = _parse_analysis_yaml(text)
    if analysis.pipeline is None:
        raise HTTPException(
            status_code=422,
            detail=(
                "reproduce mode requires an explicit pipeline in analysis.yaml; "
                "use explore mode when the pipeline is chosen by the agent"
            ),
        )
    try:
        validate_analysis_inputs(config, analysis.inputs)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return analysis


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


#: How often the API process retries a session whose execution lease lapsed.
#:
#: The startup recovery (``resume_running_sessions``) runs once, immediately —
#: while the killed process's lease is still live (TTL 300 s) — so on its own it
#: never picks a crashed session up. The queue worker retries every
#: ``RECOVERY_SWEEP_INTERVAL_S``, but a ``--no-worker`` deployment (or a split
#: one whose worker is down) has nothing to retry with: this task is that
#: retry. It is safe next to a worker: the sweep only returns sessions with a
#: lapsed or missing lease, and the claim is atomic, so a live drive is never
#: taken over (2026-11-12 audit, P1-2).
_RECOVERY_SWEEP_INTERVAL_S = 30.0


async def _recovery_sweep_loop(service: Any) -> None:
    """Re-drive stalled sessions until cancelled (one thread-pool call per tick)."""
    while True:
        await asyncio.sleep(_RECOVERY_SWEEP_INTERVAL_S)
        sweep = getattr(service, "sweep_stalled_sessions", None)
        if not callable(sweep):
            continue
        try:
            resumed = await run_in_threadpool(sweep)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("recovery sweep failed — continuing")
            continue
        if resumed:
            logger.info(
                "recovery sweep re-drove %d stalled session(s): %s",
                len(resumed),
                resumed,
            )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """FastAPI lifespan: resume interrupted sessions on startup, shut down on exit.

    Startup (§13.1): sessions that were running when the server died resume
    from their checkpoints; live Nextflow runs are attached via -resume.
    Shutdown: stop the worker pool and close the owned checkpointer
    (``SessionRunnerService.shutdown``, audit fix №8), then close the
    durable store connection (T10.9).
    """
    sweep_task: asyncio.Task[None] | None = None
    if app.state.resume_on_start:
        app.state.service.resume_running_sessions()
        # The startup pass above is a single attempt; a lease left by a killed
        # process is still live for its TTL, so recovery has to retry (see
        # _RECOVERY_SWEEP_INTERVAL_S). It runs only when this process owns
        # recovery: LOOM_RESUME_ON_START=0 is the operator saying the worker
        # process owns it, and a sweep here would quietly contradict that.
        sweep_task = asyncio.create_task(_recovery_sweep_loop(app.state.service))
    try:
        yield
    finally:
        if sweep_task is not None:
            sweep_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sweep_task
        app.state.service.shutdown()
        app.state.store.close()


#: How long a Nextflow probe result is reused by ``/ready`` (seconds).
#:
#: ``nextflow -version`` starts a JVM (1-3 s on a laptop, up to 60 s on a cold
#: container), and ``/ready`` is unauthenticated: probing on every call made a
#: single monitoring client freeze the whole event loop (measured: three
#: concurrent probes -> 9 s each, ``/health`` blocked 8.5 s, SSE not accepted).
#: The version of a binary cannot change under a running process often enough to
#: justify that cost, so a short TTL keeps readiness honest and the loop free.
_READY_PROBE_TTL_S = 30.0
_ready_probe_cache: dict[str, tuple[float, str | None, str | None]] = {}
_ready_probe_lock = threading.Lock()
#: Serialises the probe itself: concurrent cold callers share one JVM.
_ready_probe_inflight = threading.Lock()


def _nextflow_version_cached(config: Any) -> str:
    """Cached ``nextflow -version`` for ``/ready`` (thread-pool safe).

    One probe at a time: three concurrent cold ``/ready`` calls used to start
    three JVMs and occupy three pool threads (the review of the fixes caught
    that the cache only helped warm callers). A failure is cached for the same
    TTL, so a monitoring client cannot turn a missing binary into a probe
    storm; a fixed install becomes ready within one TTL, no restart.

    Raises:
        RuntimeError: The probe failed (missing binary, non-zero exit, timeout),
            re-raised from the cached message while the entry is fresh.

    """
    key = str(getattr(config, "nextflow_path", None) or "nextflow")
    hit, version, error = _probe_cache_lookup(key)
    if hit:
        return _probe_result(version, error)
    with _ready_probe_inflight:
        # A second waiter re-reads: the probe it was queued behind may have
        # just filled the cache.
        hit, version, error = _probe_cache_lookup(key)
        if hit:
            return _probe_result(version, error)
        expires = time.monotonic() + _READY_PROBE_TTL_S
        try:
            version = check_nextflow(config)
        except RuntimeError as exc:
            with _ready_probe_lock:
                _ready_probe_cache[key] = (expires, None, str(exc))
            raise
        with _ready_probe_lock:
            _ready_probe_cache[key] = (expires, version, None)
        return version


def _probe_cache_lookup(key: str) -> tuple[bool, str | None, str | None]:
    """A fresh cache entry for ``key``: (hit, version, error)."""
    now = time.monotonic()
    with _ready_probe_lock:
        entry = _ready_probe_cache.get(key)
    if entry is None or entry[0] <= now:
        return False, None, None
    return True, entry[1], entry[2]


def _probe_result(version: str | None, error: str | None) -> str:
    """The cached answer: the version, or the cached failure re-raised."""
    if error is not None:
        raise RuntimeError(error)
    return str(version)


#: Host names a loopback caller may use (its own machine).
_LOOPBACK_HOST_NAMES = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _header_host_name(value: str | None) -> str:
    """Host name of a Host header or an Origin netloc, lowercased, no port."""
    raw = (value or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("["):  # [::1]:8000
        end = raw.find("]")
        name = raw[: end + 1] if end != -1 else raw
    else:
        # One colon is a port separator; more means a bare IPv6 literal.
        name = raw.rsplit(":", 1)[0] if raw.count(":") == 1 else raw
    # "localhost." is the absolute form of the same name: a browser can send
    # it, and rejecting it was a false 403.
    return name[:-1] if name.endswith(".") else name


def _is_loopback_host(name: str) -> bool:
    """Whether a host name is the local machine (localhost / a loopback IP)."""
    if not name:
        return False
    if name in _LOOPBACK_HOST_NAMES:
        return True
    try:
        return ipaddress.ip_address(name.strip("[]")).is_loopback
    except ValueError:
        return False


def _enforce_loopback_origin(request: Request, allowed_hosts: list[str]) -> None:
    """Refuse a loopback request whose Host/Origin names a foreign site.

    A loopback peer is unauthenticated by design (spec §3.2), so the request's
    own origin is the only thing telling the operator's browser apart from a
    page it happens to have open. DNS rebinding keeps the peer loopback while
    the headers name the attacker's domain, which handed that page the whole
    API (read /export/all and /settings/llm, create sessions) even with a
    password set. Safe methods are exempt from the Origin rule (a plain GET
    cannot change state) but not from the Host rule.

    Raises:
        HTTPException: 403 when the Host is not a loopback name (and not in
            ``LOOM_ALLOWED_HOSTS``), or when an unsafe method arrives from a
            cross-site context.

    """
    host = _header_host_name(request.headers.get("host"))
    trusted = {item.strip().lower().rstrip(".") for item in allowed_hosts if item.strip()}
    if host and not _is_loopback_host(host) and host not in trusted:
        raise HTTPException(
            status_code=403,
            detail=(
                f"untrusted Host header {host!r} for a loopback caller; "
                "add it to LOOM_ALLOWED_HOSTS if this is a same-host proxy"
            ),
        )
    if request.method in _SAFE_METHODS:
        return
    site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    # same-site is the operator's own machine on another port (the Vite dev
    # server, a notebook): still local, and the Origin rule below decides.
    if site and site not in {"same-origin", "none", "same-site"}:
        raise HTTPException(status_code=403, detail="cross-site request rejected")
    origin = (request.headers.get("origin") or "").strip()
    if not origin:
        return
    if origin == "null":
        raise HTTPException(status_code=403, detail="cross-site request rejected")
    origin_host = _header_host_name(urlsplit(origin).netloc)
    # The request Host is what the browser typed, which a same-host proxy may
    # rewrite to an internal name; LOOM_ALLOWED_HOSTS is the operator's list of
    # trusted names for this install, so an Origin naming one of them is the
    # same deployment talking to itself.
    if _is_loopback_host(origin_host) or origin_host == host or origin_host in trusted:
        return
    raise HTTPException(status_code=403, detail="cross-site request rejected")


def _reset_ready_probe_cache() -> None:
    """Forget cached probes (tests and an explicit operator refresh)."""
    with _ready_probe_lock:
        _ready_probe_cache.clear()


def _resume_on_start_default() -> bool:
    """Whether startup re-drives running sessions (LOOM_RESUME_ON_START).

    A deployment that runs a separate ``loom worker`` must disable this for
    the API process: both processes would otherwise re-drive the same
    sessions and launch duplicate Nextflow runs on the same work dir.
    """
    raw = os.getenv("LOOM_RESUME_ON_START")
    if raw is None:
        return True
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _drain(service: Any, timeout_s: float, *, poll_s: float = 0.1) -> int:
    """Wait for active sessions, cancelling whatever runs at the deadline.

    Args:
        service: Session runner service (``active_session_ids`` and
            ``cancel_session`` — the normal cancel path, not a kill).
        timeout_s: How long to wait before cancelling; 0 cancels immediately.
        poll_s: Poll interval while waiting.

    Returns:
        How many sessions had to be cancelled at the deadline (0 = clean drain).

    """
    deadline = time.monotonic() + max(timeout_s, 0.0)
    while True:
        active = list(service.active_session_ids())
        if not active:
            return 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            for session_id in active:
                service.cancel_session(session_id)
            return len(active)
        time.sleep(min(poll_s, remaining))


def _image_commit() -> str | None:
    """Commit baked into the image at build time (the container has no .git)."""
    value = os.getenv("LOOM_GIT_SHA", "").strip()
    return value or None


def _git_head() -> str | None:
    """Full SHA of the checked-out commit; the image label outside a checkout."""
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return _image_commit()
    if completed.returncode != 0:
        return _image_commit()
    return completed.stdout.strip() or _image_commit()


#: How often the update watchdog re-reads the updater state file (seconds).
_UPDATE_WATCH_S = 3.0


def _update_headers(token: str) -> dict[str, str]:
    """Bearer header for the updater; an empty token keeps the internal call open."""
    return {"Authorization": f"Bearer {token}"} if token else {}


def _lift_update_maintenance(app: FastAPI, reason: str) -> None:
    """Undo maintenance after a failed update, so the server keeps serving.

    A successful update recreates this process, so only the failure paths reach
    here: the updater reported ``failed`` before touching the stack, or it never
    finished. Lifting twice is harmless.
    """
    if not app.state.draining and not app.state.updating:
        return
    app.state.draining = False
    app.state.updating = False
    logger.warning("update maintenance lifted: %s", reason)


def _watch_update(app: FastAPI, requested_at: str) -> None:
    """Lift maintenance when the updater fails before the restart (or hangs).

    Runs in a daemon thread: the request must answer 202 before the API is
    recreated under it. The state file is the only channel — the updater never
    calls back into a process it is about to replace.
    """
    timeout_s = max(app.state.config.update_timeout_s, 0)

    def watch() -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            time.sleep(_UPDATE_WATCH_S)
            state = read_state(app.state.config.update_state)
            if state.get("state") == "failed" and (state.get("updated_at") or "") >= requested_at:
                _lift_update_maintenance(app, "the updater reported a failed update")
                return
        _lift_update_maintenance(app, f"the updater did not finish in {timeout_s} s")

    threading.Thread(target=watch, name="loom-update-watch", daemon=True).start()


def create_app(
    config: LoomConfig | None = None,
    *,
    service: SessionRunnerService | None = None,
    resume_on_start: bool | None = None,
) -> FastAPI:
    """Build the Loom FastAPI application (Этап 0 scaffold + WP2 execution).

    Args:
        config: Loom configuration; defaults to ``LoomConfig()``.
        service: Pre-built session runner service (tests inject fakes);
            None → built from the store and config with real defaults.
        resume_on_start: Re-drive ``running`` sessions in the startup hook.
            None → LOOM_RESUME_ON_START (default true). Disable it when a
            separate worker process owns recovery.

    Returns:
        Configured FastAPI instance. State: ``config``, durable
        ``store`` (SessionStore, sqlite §11), ``service``
        (SessionRunnerService), lazily built ``registry`` (RegistryIndex).

    """
    app_config = config or LoomConfig()
    # The interactive docs are registered outside the auth dependency, so an
    # unauthenticated deployment would publish the whole API schema.
    docs_enabled = not app_config.api_token
    app = FastAPI(
        title="Loom",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )
    # The SPA ships ~600 KB of JS and the JSON payloads are chatty; without
    # compression a remote (VPN) client pays for both on every load. Starlette
    # skips text/event-stream itself, so SSE framing is untouched, and the
    # threshold keeps small JSON answers uncompressed.
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.state.config = app_config
    app.state.resume_on_start = (
        resume_on_start if resume_on_start is not None else _resume_on_start_default()
    )
    app.state.store = SessionStore(app.state.config.db_path)
    app.state.artifacts = LocalStore(app.state.config.artifact_root)
    # The service owns the one runtime: the agent loop drives interactive
    # same plan executor, so there is no launcher to inject (spec §4).
    app.state.service = service or SessionRunnerService(app.state.store, app.state.config)
    # When this process came up — "/system/version" answers "what do I run".
    app.state.started_at = datetime.now(UTC).isoformat()
    # The commit /system/version reports; tests replace this with a fake.
    app.state.git_head = _git_head
    # Managed drain (spec §2.2.3): maintenance flag for POST /system/drain.
    app.state.draining = False
    # Docker self-update (spec §2.2, 2026-11-13): this process only asks the
    # updater sibling, which owns the Docker socket and pulls the new image.
    # The client is shared (httpx is thread-safe) and replaceable in tests.
    app.state.updating = False
    app.state.update_http = httpx.Client(timeout=20.0)
    app.state.update_lock = threading.Lock()

    @app.exception_handler(AuditJournalError)
    async def audit_journal_unavailable(_request: Request, exc: AuditJournalError) -> JSONResponse:
        """An audited action that cannot be attested is unavailable, not a bug.

        503 instead of a bare 500: the request is fine, the journal is not, and
        the message names the fix (restore the key file, or run
        'loom audit seal' for a journal that predates the chain).
        """
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    # Optional bearer-token auth (audit fix #1): the token is read once at app
    # creation from ``LoomConfig.api_token`` (env override ``LOOM_API_TOKEN``).
    # When set, every route except ``/health`` and ``/ready`` requires
    # ``Authorization: Bearer <token>``; when unset → open local dev mode.
    api_token = app.state.config.api_token
    # Single-user password login (spec §3): the record is read once at startup,
    # but through a live holder so the first-run setup and a later password
    # change take effect without a restart. A corrupt file raises here instead
    # of silently degrading to open mode.
    auth_state = AuthState.load(app.state.config.auth_file)
    app.state.auth = auth_state
    # Kept for callers that read the record off the app; it is a startup
    # snapshot, the live value is app.state.auth.record.
    app.state.auth_record = auth_state.record
    app.state.login_limiter = RateLimiter()

    def verify_token(request: Request, authorization: str | None = Header(default=None)) -> None:
        """Authenticate by bearer header (CLI/API) or by browser cookie (SPA).

        Order (spec §3.2): a loopback caller needs nothing, the bearer token
        stays the machine path, then the password login cookie, then the
        legacy token cookie. The cookie paths exist because ``EventSource``
        cannot send an ``Authorization`` header; ``POST /auth/session``
        exchanges the launch token for one and ``POST /auth/login`` issues the
        password one. Unsafe methods authenticated by cookie additionally
        require a same-origin fetch context (``SameSite`` is the first line of
        defence, this is the second).
        """
        record = auth_state.record
        # A loopback caller is unauthenticated by design, so its own origin is
        # the only thing separating the operator's browser from a page it has
        # open (DNS rebinding). This runs FIRST: the credential-less branch
        # below returns early, and that branch is the DEFAULT `loom serve`
        # install -- exactly where the check must not be skipped (review of
        # the fixes, 2026-11-12: it was, and the P1 was still open).
        if request_is_loopback(request):
            _enforce_loopback_origin(
                request, list(getattr(app.state.config, "allowed_hosts", []) or [])
            )
        if not api_token and record is None:
            # No credential configured at all. Loopback stays open (spec §3.2).
            # Setup mode is the only state where a credential-less non-loopback
            # caller is reachable by design — ``require_secure_bind`` refuses
            # that bind otherwise — so there the answer is "not set up yet",
            # never open. The insecure-bind opt-out keeps its documented open
            # contract, which is why this is not unconditional.
            if app.state.config.setup_allowed and not request_is_loopback(request):
                raise HTTPException(status_code=401, detail="authentication is not configured yet")
            return
        if request_is_loopback(request):
            return
        if api_token and authorization and tokens_equal(authorization, f"Bearer {api_token}"):
            return
        cookie_authenticated = verify_login_cookie(record, request.cookies.get(LOGIN_COOKIE)) or (
            api_token is not None and verify_cookie(api_token, request.cookies.get(SESSION_COOKIE))
        )
        if cookie_authenticated:
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                site = request.headers.get("sec-fetch-site")
                if site is not None:
                    if site not in {"same-origin", "none"}:
                        raise HTTPException(status_code=403, detail="cross-site request rejected")
                else:
                    # Older browsers do not send Sec-Fetch-Site; fall back to
                    # Origin. A missing Origin stays allowed (same-origin
                    # navigations, curl) — SameSite still gates browsers.
                    origin = request.headers.get("origin")
                    if origin and urlsplit(origin).netloc != request.headers.get("host", ""):
                        raise HTTPException(status_code=403, detail="cross-site request rejected")
            return
        raise HTTPException(status_code=401, detail="Unauthorized")

    secure = [Depends(verify_token)]

    # -- LLM provider settings (settings dialog) ------------------------------
    # The pilot runs one deployment for one operator: pointing it at another
    # OpenAI-compatible endpoint (a proxy, a local server) must not need a file
    # edit and a restart, so the dialog reads and writes this override.

    @app.get("/settings/llm", dependencies=secure)
    async def get_llm_settings() -> dict[str, Any]:
        """Effective provider of the next session; the key is masked."""
        return _llm_settings_view(app.state.config)

    @app.put("/settings/llm", dependencies=secure)
    async def put_llm_settings(request: LlmSettingsRequest) -> dict[str, Any]:
        """Persist the provider override; it applies without a restart."""
        settings = _validated_llm_settings(app.state.config, request)
        try:
            save_llm_settings(app.state.config, settings)
        except OSError as exc:
            raise HTTPException(
                status_code=503, detail=f"settings are not writable: {exc}"
            ) from exc
        app.state.store.add_audit(
            app.state.config.actor,
            "settings.llm",
            None,
            f"source={settings.source} model={settings.model} base_url={settings.base_url}",
        )
        logger.info(
            "LLM provider override saved: source=%s model=%s", settings.source, settings.model
        )
        return _llm_settings_view(app.state.config)

    @app.post("/settings/llm/test", dependencies=secure)
    def test_llm_settings(request: LlmSettingsRequest | None = None) -> dict[str, Any]:
        """One tiny call with the posted (or saved) settings; never saves."""
        from loom.llm.factory import get_llm

        settings = _validated_llm_settings(app.state.config, request or LlmSettingsRequest())
        # A key/base URL typed in the dialog wins; an untouched field keeps the
        # deployment's value, so "Проверить" tests exactly what the next run
        # would use (the stored file never receives the environment's key).
        try:
            model = get_llm(
                model=settings.model,
                source=settings.source,  # type: ignore[arg-type]
                base_url=settings.base_url or app.state.config.base_url,
                api_key=settings.api_key or app.state.config.api_key or "EMPTY",
            )
            reply = model.invoke("ping")
        except Exception as exc:  # a provider error is the answer, not a crash
            return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
        content = getattr(reply, "content", reply)
        return {"ok": True, "detail": str(content)[:200]}

    # Registered before the browser routers: their /sessions/{session_id} route
    # would otherwise shadow this literal path (memory §1.3).
    @app.get("/sessions/search", dependencies=secure)
    async def search_sessions(q: str) -> dict[str, Any]:
        """Past sessions whose task or transcript mentions the query."""
        return {"results": app.state.store.search_sessions(q)}

    # Browser surface (WP11): login/logout, the session browser the SPA reads,
    # and the SPA itself. All additive — the bearer API above is unchanged.
    app.include_router(build_public_router(app.state.config, auth_state))

    app.include_router(
        build_private_router(
            app.state.config,
            app.state.store,
            app.state.artifacts,
            verify_token,
            service=app.state.service,
        )
    )
    # Pilot surface (modes, data roots, inbox, export, audit).
    app.include_router(
        build_system_router(
            app.state.config,
            app.state.store,
            app.state.artifacts,
            verify_token,
            service=app.state.service,
        )
    )
    # Per-session skills (project toggles) and browser uploads/previews.
    app.include_router(
        build_skills_router(app.state.config, app.state.store, app.state.service, verify_token)
    )
    app.include_router(build_uploads_router(app.state.config, app.state.store, verify_token))

    # -- request-id middleware (T15) ------------------------------------------
    # Every request gets an id (incoming ``X-Request-ID`` or a fresh uuid4
    # hex), echoed in the response header and attached to log records via
    # ``request_id_var`` while the request is in flight.

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next: Any) -> Response:
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
        token = request_id_var.set(request_id)
        started = time.perf_counter()
        try:
            response = await call_next(request)
        finally:
            request_id_var.reset(token)
        response.headers["X-Request-ID"] = request_id
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        logger.info(
            "http_request method=%s path=%s status=%s duration_ms=%.1f",
            request.method,
            request.url.path,
            response.status_code,
            (time.perf_counter() - started) * 1000.0,
        )
        return response

    # -- liveness / readiness ------------------------------------------------

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        return HealthResponse()

    @app.get("/ready", response_model=ReadyResponse)
    async def ready() -> ReadyResponse:
        llm_status = _llm_config_status(app.state.config)
        sqlite_status = _sqlite_status(app.state.config)
        try:
            # Off the event loop: nextflow -version starts a JVM (1-60 s). A
            # sync call here froze every HTTP and SSE response for its whole
            # duration, and this route needs no credential (measured in the
            # 2026-11-12 audit: three probes -> 9 s each, /health blocked 8.5 s).
            version = await run_in_threadpool(_nextflow_version_cached, app.state.config.nextflow)
        except RuntimeError as exc:
            # §2.5 fail-fast: report before the first session, not at call time.
            raise HTTPException(
                status_code=503,
                detail=f"nextflow not ready: {exc}",
            ) from exc
        if llm_status != "ok":
            raise HTTPException(
                status_code=503,
                detail=f"LLM config not ready: {llm_status}",
            )
        if sqlite_status != "ok":
            raise HTTPException(
                status_code=503,
                detail=f"sqlite not ready: {sqlite_status}",
            )
        return ReadyResponse(status="ok", nextflow=version, llm=llm_status, sqlite=sqlite_status)

    # -- metrics (T15) ---------------------------------------------------------

    @app.get("/metrics", dependencies=secure)
    async def metrics() -> Response:
        """Prometheus text exposition (T15).

        Aggregates are computed at scrape time from the durable store —
        session counters by status, run durations and session error events
        (see [loom/server/metrics.py](loom/server/metrics.py) for the metric
        names). Protected by the bearer token like the other endpoints.
        """
        return Response(content=render_metrics(app.state.store), media_type=METRICS_CONTENT_TYPE)

    # -- system: version and drain (spec §2.1) --------------------------------

    @app.get("/system/version", response_model=VersionResponse, dependencies=secure)
    def system_version() -> VersionResponse:
        """Which build this process runs, and how it is deployed."""
        return VersionResponse(
            version=__version__,
            commit=app.state.git_head(),
            started_at=app.state.started_at,
            deploy=app.state.config.deploy_kind,
        )

    @app.post("/system/drain", response_model=DrainResponse, dependencies=secure)
    def system_drain() -> DrainResponse:
        """Enter maintenance and wait for active runs (spec §2.2.3).

        New sessions are refused from this moment; runs that outlive
        ``drain_timeout_s`` are stopped through the normal cancel path, and the
        durable recovery re-drives them after the restart. The flag stays on:
        the caller is expected to update and restart next.
        """
        app.state.draining = True
        try:
            cancelled = _drain(app.state.service, app.state.config.drain_timeout_s)
        except Exception as exc:
            # The flag stays on only after a successful drain: an unexpected
            # error would otherwise refuse new sessions until a restart.
            app.state.draining = False
            raise HTTPException(
                status_code=500,
                detail=(
                    f"the drain failed: {exc}; maintenance was lifted and the server "
                    "keeps serving — retry, or stop the server manually"
                ),
            ) from exc
        return DrainResponse(draining=True, active_sessions=cancelled)

    # -- system: Docker self-update (spec §2.2, 2026-11-13) --------------------

    @app.get("/system/update", response_model=UpdateCheckResponse, dependencies=secure)
    def system_update_check(refresh: bool = Query(default=False)) -> UpdateCheckResponse:
        """Whether the registry serves a newer image than this deployment runs.

        The updater sibling owns the Docker socket and the host registry
        credentials, so it performs the probe (``docker manifest inspect``);
        this authenticated route is the proxy the SPA calls. A native checkout
        has no image to track and says so instead of guessing.
        """
        if app_config.deploy_kind != "docker":
            return UpdateCheckResponse(
                supported=False,
                reason="native",
                detail="native deployment: run 'loom update' on the host",
            )
        if not app_config.updater_url:
            return UpdateCheckResponse(
                supported=False,
                reason="not-configured",
                detail="no updater service is configured (LOOM_UPDATER_URL)",
            )
        try:
            response = app.state.update_http.get(
                f"{app_config.updater_url}/check",
                params={"refresh": "1" if refresh else "0"},
                headers=_update_headers(app_config.updater_token),
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            return UpdateCheckResponse(
                supported=True,
                image=app_config.update_image or None,
                available=None,
                detail=f"updater unavailable: {exc}",
            )
        return UpdateCheckResponse(
            supported=True,
            available=payload.get("available"),
            image=payload.get("image") or app_config.update_image or None,
            current_digest=payload.get("current_digest"),
            latest_digest=payload.get("latest_digest"),
            checked_at=payload.get("checked_at"),
            reason=payload.get("reason"),
            detail=payload.get("detail"),
        )

    @app.post(
        "/system/update",
        response_model=UpdateStartResponse,
        status_code=202,
        dependencies=secure,
    )
    def system_update() -> UpdateStartResponse:
        """Drain, then let the updater pull and recreate the containers.

        The response leaves before the recreate: the SPA polls
        ``/system/update/status`` and ``/system/version`` while the API
        disappears. Maintenance is lifted again when the updater reports a
        pre-restart failure (or the timeout passes), so a failed pull cannot
        leave the server refusing sessions until the next restart.
        """
        if app_config.deploy_kind != "docker":
            raise HTTPException(
                status_code=409,
                detail="this is a native deployment: run 'loom update' on the host",
            )
        if not app_config.updater_url:
            raise HTTPException(
                status_code=503,
                detail="no updater service is configured (LOOM_UPDATER_URL)",
            )
        with app.state.update_lock:
            if app.state.updating:
                raise HTTPException(status_code=409, detail="an update is already running")
            app.state.updating = True
        app.state.draining = True
        try:
            cancelled = _drain(app.state.service, app_config.drain_timeout_s)
        except Exception as exc:
            app.state.draining = False
            app.state.updating = False
            raise HTTPException(
                status_code=500,
                detail=(
                    f"the drain failed: {exc}; maintenance was lifted and the server keeps serving"
                ),
            ) from exc
        # The intent is attested before anything is touched: an audited action
        # that cannot be recorded must not start a restart. The global handler
        # turns the error into a 503; maintenance is lifted here so the server
        # keeps serving instead of refusing sessions until the next boot.
        try:
            app.state.store.add_audit(
                app_config.actor, "system.update", None, f"image={app_config.update_image}"
            )
        except AuditJournalError:
            app.state.draining = False
            app.state.updating = False
            raise
        # Stamped before the updater is asked: a failure can land before this
        # request finishes, and the watchdog compares the state file against
        # this instant to tell a stale "failed" from the run it started.
        requested_at = datetime.now(UTC).isoformat()
        try:
            response = app.state.update_http.post(
                f"{app_config.updater_url}/apply",
                json={"image": app_config.update_image},
                headers=_update_headers(app_config.updater_token),
            )
            response.raise_for_status()
        except (httpx.HTTPError, ValueError) as exc:
            app.state.draining = False
            app.state.updating = False
            raise HTTPException(
                status_code=503,
                detail=f"updater unavailable: {exc}; maintenance was lifted",
            ) from exc
        _watch_update(app, requested_at)
        return UpdateStartResponse(started=True, draining=True, active_sessions=cancelled)

    @app.get(
        "/system/update/status",
        response_model=UpdateStatusResponse,
        dependencies=secure,
    )
    def system_update_status() -> UpdateStatusResponse:
        """The updater's last/current phase, read from the shared state file."""
        return UpdateStatusResponse(**read_state(app_config.update_state))

    # -- registry ------------------------------------------------------------

    @app.get("/pipelines", response_model=PipelineListResponse, dependencies=secure)
    async def pipelines() -> PipelineListResponse:
        registry = _get_registry(app)
        return PipelineListResponse(
            entries=[e.model_dump(mode="json") for e in registry.all_entries()],
            errors=[{"path": str(path), "error": message} for path, message in registry.errors()],
        )

    @app.get(
        "/pipelines/catalog",
        response_model=PipelineCatalogResponse,
        dependencies=secure,
    )
    async def pipeline_catalog(
        q: str = Query(default="", max_length=120),
    ) -> PipelineCatalogResponse:
        """Search the curated nf-core index; discovery never selects automatically."""
        installed = _installed_nfcore_slugs(_get_registry(app))
        return PipelineCatalogResponse(
            entries=[
                PipelineCatalogItem(
                    name=entry.name,
                    slug=entry.slug,
                    description=entry.description,
                    latest_version=entry.latest_version,
                    analysis_type=entry.analysis_type.value,
                    input_types=list(entry.input_types),
                    reference_required=entry.reference_required,
                    installed=entry.slug in installed,
                )
                for entry in search_catalog(q)
            ]
        )

    @app.post(
        "/pipelines/requests",
        response_model=PipelineRequestResponse,
        status_code=201,
        dependencies=secure,
    )
    async def create_pipeline_request(request: PipelineRequestModel) -> PipelineRequestResponse:
        """Create a non-selectable draft for an nf-core pipeline.

        The draft is written with ``tier: optional`` and ``status: draft``.
        Approval is a separate human decision; promotion to the selector core is
        another one.
        """
        try:
            result = request_pipeline(
                app.state.config.registry_path,
                request.name,
                revision=request.revision,
                analysis_type=request.analysis_type,
                description=request.description,
                input_types=request.input_types,
                reference_required=request.reference_required,
                organism_scope=request.organism_scope,
                requested_by=app.state.config.actor,
            )
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail=f"registry unavailable: {exc}") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(status_code=503, detail=f"registry is not writable: {exc}") from exc

        _invalidate_registry(app)
        app.state.store.add_audit(
            app.state.config.actor,
            "pipeline.request",
            None,
            f"name={result.spec.name} revision={result.spec.nextflow.revision}",
        )
        return PipelineRequestResponse(
            entry=_pipeline_entry(result.spec),
            checks=result.checks,
            warnings=result.warnings,
        )

    @app.post(
        "/pipelines/{name}/approve",
        response_model=PipelineMutationResponse,
        dependencies=secure,
    )
    async def approve_pipeline_route(name: str) -> PipelineMutationResponse:
        """Approve a reviewed draft; it remains optional until promoted."""
        try:
            spec = approve_pipeline(
                app.state.config.registry_path, name, actor=app.state.config.actor
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PipelineStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(status_code=503, detail=f"registry is not writable: {exc}") from exc

        _invalidate_registry(app)
        app.state.store.add_audit(
            app.state.config.actor, "pipeline.approve", None, f"name={spec.name}"
        )
        return PipelineMutationResponse(entry=_pipeline_entry(spec))

    @app.post(
        "/pipelines/{name}/promote",
        response_model=PipelineMutationResponse,
        dependencies=secure,
    )
    async def promote_pipeline_route(
        name: str, body: PipelinePromoteRequest | None = None
    ) -> PipelineMutationResponse:
        """Add an approved optional pipeline to the curated selector core.

        ``tier=core`` is the selector gate, so the route refuses a pipeline whose
        manifest still has no calibrated thresholds or only glob placeholders
        for its outputs (2026-11-12 audit: an empty draft became selector-visible
        in two requests). An operator who accepts that risk sends
        ``{"acknowledge_unverified": true}``; the acknowledgement is audited.
        """
        acknowledge = bool(body and body.acknowledge_unverified)
        try:
            spec = promote_pipeline(
                app.state.config.registry_path,
                name,
                actor=app.state.config.actor,
                acknowledge_unverified=acknowledge,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PipelineStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(status_code=503, detail=f"registry is not writable: {exc}") from exc

        _invalidate_registry(app)
        app.state.store.add_audit(
            app.state.config.actor, "pipeline.promote", None, f"name={spec.name}"
        )
        if acknowledge:
            # A second row: the promotion itself keeps its stable detail, and
            # the acknowledgement is never silent (core is a promise).
            app.state.store.add_audit(
                app.state.config.actor,
                "pipeline.promote.acknowledged",
                None,
                f"name={spec.name} unverified={promotion_readiness(spec)}",
            )
        return PipelineMutationResponse(entry=_pipeline_entry(spec))

    @app.get(
        "/pipelines/{name}/estimate",
        response_model=PipelineEstimateResponse,
        dependencies=secure,
    )
    async def pipeline_estimate(name: str) -> PipelineEstimateResponse:
        """Historical wall-clock range of finished runs plus manifest resources.

        The SPA has always called this route (webapp/src/api/client.ts) and the
        server never had it: the promise silently degraded to "Нет истории"
        even with a long run history (2026-11-12 audit). The numbers come from
        the same rows the cost view aggregates, so both views agree.
        """
        registry = _get_registry(app)
        spec = next((item for item in registry.all_specs() if item.name == name), None)
        if spec is None:
            raise HTTPException(status_code=404, detail=f"unknown pipeline: {name}")
        resources = (
            {"cpus": spec.resources.cpus, "memory_gb": spec.resources.memory_gb}
            if spec.resources is not None
            else None
        )
        samples = app.state.store.estimate_for_pipeline(spec.name)
        if not samples:
            return PipelineEstimateResponse(
                pipeline=spec.name,
                available=False,
                samples=0,
                source="runs",
                note="no finished run with recorded compute time yet",
                version=spec.version,
                resources=resources,
            )
        return PipelineEstimateResponse(
            pipeline=spec.name,
            available=True,
            samples=len(samples),
            seconds_min=min(samples),
            seconds_max=max(samples),
            seconds_median=float(statistics.median(samples)),
            source="runs",
            note="wall-clock seconds of finished runs (costs.compute_seconds)",
            version=spec.version,
            resources=resources,
        )

    # -- skills (docs/agent-auto.md §7; the management UI) --------------------

    def _skill_service() -> SkillsService:
        return app.state.service.skills_service()

    @app.get("/skills", response_model=SkillListResponse, dependencies=secure)
    async def list_skills() -> SkillListResponse:
        service = _skill_service()
        return SkillListResponse(
            skills=[SkillView(**item) for item in service.list_skills()],
            roots=service.roots,
        )

    @app.get("/skills/{name}", response_model=SkillDetail, dependencies=secure)
    async def get_skill(name: str) -> SkillDetail:
        try:
            return SkillDetail(**_skill_service().detail(name))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.patch("/skills/{name}", response_model=SkillDetail, dependencies=secure)
    async def toggle_skill(name: str, request: SkillToggleRequest) -> SkillDetail:
        if request.enabled is None and request.pinned is None and request.required is None:
            raise HTTPException(
                status_code=422, detail="one of enabled/pinned/required is required"
            )
        try:
            detail, action = _skill_service().set_policy(
                name,
                enabled=request.enabled,
                pinned=request.pinned,
                required=request.required,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (SkillError, ValueError) as exc:
            raise HTTPException(
                status_code=exc.status if isinstance(exc, SkillError) else 422, detail=str(exc)
            ) from exc
        app.state.store.add_audit(app.state.config.actor, action, None, f"name={name}")
        return SkillDetail(**detail)

    @app.post("/skills", response_model=SkillDetail, status_code=201, dependencies=secure)
    async def create_skill(request: SkillCreateRequest) -> SkillDetail:
        try:
            detail = _skill_service().create(
                name=request.name,
                description=request.description,
                when=request.when,
                category=request.category,
                pipelines=request.pipelines,
                version=request.version,
                body=request.body,
            )
        except SkillError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        app.state.store.add_audit(
            app.state.config.actor, "skill.create", None, f"name={request.name}"
        )
        return SkillDetail(**detail)

    @app.put("/skills/{name}", response_model=SkillDetail, dependencies=secure)
    async def update_skill(name: str, request: SkillUpdateRequest) -> SkillDetail:
        try:
            detail = _skill_service().update(
                name,
                description=request.description,
                when=request.when,
                category=request.category,
                pipelines=request.pipelines,
                version=request.version,
                body=request.body,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except SkillError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        app.state.store.add_audit(app.state.config.actor, "skill.update", None, f"name={name}")
        return SkillDetail(**detail)

    @app.delete("/skills/{name}", dependencies=secure)
    async def delete_skill(name: str) -> dict[str, str]:
        try:
            result = _skill_service().delete(name)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except SkillError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        app.state.store.add_audit(app.state.config.actor, "skill.delete", None, f"name={name}")
        return result

    # -- sessions (durable store §11; graph execution — Этап 1) ----------------

    @app.post("/sessions", response_model=SessionCreated, status_code=201, dependencies=secure)
    async def create_session(request: TaskRequest) -> SessionCreated:
        if app.state.draining:
            # Maintenance (spec §2.2.3): an update is in flight or the restart
            # is imminent, so new work would be lost.
            raise HTTPException(
                status_code=503,
                detail="the server is draining for an update: retry in a moment",
            )
        if request.mode == "reproduce" and not request.analysis_yaml:
            raise HTTPException(
                status_code=422,
                detail=(
                    "reproduce mode requires analysis.yaml with an explicit pipeline; "
                    "explore mode is the natural-language path"
                ),
            )
        data_dir = _validated_data_dir(app.state.config, request.data_dir)
        pipeline_name: str | None = None
        if request.analysis_yaml:
            if request.mode == "reproduce":
                analysis = _validated_reproduce_manifest(app.state.config, request.analysis_yaml)
            else:
                analysis = _parse_analysis_yaml(request.analysis_yaml)
                try:
                    validate_analysis_inputs(app.state.config, analysis.inputs)
                except ValueError as exc:
                    raise HTTPException(status_code=422, detail=str(exc)) from exc
            pipeline_name = analysis.pipeline
            if request.mode == "reproduce" and data_dir:
                _validate_expected_files(analysis, data_dir)
        session_id = uuid.uuid4().hex
        app.state.store.create_session(
            session_id,
            source="interactive",
            task_text=request.task_text,
            analysis_yaml=request.analysis_yaml,
            manifest_dir=data_dir if request.mode == "reproduce" else None,
            mode=request.mode,
            data_dir=data_dir,
            actor=app.state.config.actor,
            pipeline_name=pipeline_name,
            agent_mode=request.agent_mode or app.state.config.agent_mode,
        )
        app.state.store.add_audit(
            app.state.config.actor,
            "session.create",
            session_id,
            f"mode={request.mode} source=interactive",
        )
        # T9.4: do NOT enqueue here. A session created without `analysis_yaml`
        # must stay `pending` until POST /task — enqueueing it now lets the
        # worker dequeue a task-less session and mark it `failed` (compat: T5.1).
        return SessionCreated(session_id=session_id)

    @app.post("/sessions/{session_id}/task", response_model=TaskAccepted, dependencies=secure)
    async def submit_task(session_id: str, request: TaskRequest) -> TaskAccepted:
        session = _get_session(app, session_id)
        if session["status"] != "pending":
            raise HTTPException(
                status_code=409,
                detail=f"session {session_id} is {session['status']!r}, expected 'pending'",
            )
        # The mode is fixed at creation: a client cannot turn a reproduce run
        # into an exploratory one (or vice versa) after the fact.
        session_mode = session.get("mode") or "explore"
        if request.agent_mode is not None:
            # The SPA creates and submits in one round trip; the run mode it
            # names applies while the session has not started yet.
            app.state.store.set_agent_mode(session_id, request.agent_mode)
        selected_dir: str | None = None
        if request.data_dir is not None:
            selected_dir = _validated_data_dir(app.state.config, request.data_dir)
            app.state.store.set_data_dir(session_id, selected_dir)
            if session_mode == "reproduce" and selected_dir:
                # The selected folder anchors relative inputs and expected files.
                app.state.store.set_manifest_dir(session_id, selected_dir)
        manifest_dir = selected_dir or session.get("manifest_dir")
        analysis: AnalysisSpec | None = None
        if session_mode == "reproduce":
            manifest_text = request.analysis_yaml or session.get("analysis_yaml")
            if not manifest_text:
                raise HTTPException(
                    status_code=422,
                    detail="reproduce mode requires analysis.yaml with an explicit pipeline",
                )
            analysis = _validated_reproduce_manifest(app.state.config, manifest_text)
            if manifest_dir:
                _validate_expected_files(analysis, manifest_dir)
            if analysis.pipeline:
                app.state.store.set_pipeline_name(session_id, analysis.pipeline)
        if request.analysis_yaml:
            analysis = _parse_analysis_yaml(request.analysis_yaml)
            try:
                validate_analysis_inputs(app.state.config, analysis.inputs)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            if analysis.expected_results is not None and not manifest_dir:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "analysis.yaml declares expected_results, but no folder was "
                        "selected; choose the manifest folder with the data picker "
                        "(or use the CLI/reproduce path, or inline ground_truth)"
                    ),
                )
            if analysis.pipeline is None and not (request.task_text or session.get("task_text")):
                # Agent path without any natural-language task.
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "no explicit pipeline in analysis.yaml: the agent "
                        "requires task_text on the session"
                    ),
                )
        # T11.6: text-only submissions (and analysis.yaml with ``pipeline:
        # null``) are accepted — the worker dispatches them through the
        # agent path, consistent with ``create_session``, which
        # already stores task_text-only sessions.
        #
        # T5.1: interactive sessions go through the queue like batch ones —
        # a direct `start_session` here would bypass the worker and ignore
        # `nextflow.max_concurrent_runs`. The worker dispatches (it reads
        # `analysis_yaml` from the store and starts the session), so the
        # session stays `pending` until a slot is free.
        #
        # T9.4: enqueueing happens here — once `analysis_yaml` exists —
        # instead of in `create_session`; the worker would otherwise dequeue
        # a task-less session and mark it `failed`.
        #
        # P2-11: the status check and the enqueue are one store transaction.
        # A pending session that is already queued (waiting for a free slot)
        # accepts a corrected re-submit in place; the queue keeps one row.
        # The claim only fails once the worker has actually dispatched the
        # session (dequeue flips it to `running` atomically), which can happen
        # between the status check above and the claim — report the real
        # status instead of the old, misleading "concurrent request" message.
        if not app.state.store.claim_task_and_enqueue(
            session_id,
            task_text=request.task_text,
            analysis_yaml=request.analysis_yaml,
            priority=INTERACTIVE_PRIORITY,
        ):
            current = app.state.store.get_session(session_id)
            if current is None:
                raise HTTPException(status_code=404, detail=f"unknown session: {session_id}")
            raise HTTPException(
                status_code=409,
                detail=f"session {session_id} is {current['status']!r}, expected 'pending'",
            )
        app.state.store.add_audit(
            app.state.config.actor,
            "session.submit",
            session_id,
            f"mode={session_mode}",
        )
        return TaskAccepted()

    @app.post(
        "/sessions/{session_id}/messages",
        response_model=TaskAccepted,
        dependencies=secure,
    )
    async def continue_session(session_id: str, request: ContinueRequest) -> TaskAccepted:
        """Append a follow-up turn to a finished agent session (one dialogue).

        A live session takes the same message as a queued steer (spec §1.2): it
        is delivered as a user turn at the next step boundary instead of being
        rejected with 409.
        """
        session = _get_session(app, session_id)
        if session["status"] in STEERABLE_STATUSES:
            try:
                app.state.service.queue_message(session_id, request.task_text)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            app.state.store.add_audit(
                app.state.config.actor,
                "session.steer",
                session_id,
                "queued via /messages",
            )
            return TaskAccepted(status="queued")
        try:
            # The service publishes the user turn before it starts the drive:
            # publishing here would race a fast `done` and lose the message.
            app.state.service.continue_session(session_id, request.task_text)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        app.state.store.add_audit(
            app.state.config.actor,
            "session.message",
            session_id,
            "follow-up",
        )
        return TaskAccepted()

    # -- flow control (spec section 1.2: pause / steer / rewind) ------------------

    @app.post(
        "/sessions/{session_id}/pause",
        response_model=PauseResponse,
        dependencies=secure,
    )
    async def pause_session(session_id: str) -> PauseResponse:
        """Pause the drive at the next step boundary (the state is kept)."""
        _get_session(app, session_id)
        try:
            status = app.state.service.pause_session(session_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        app.state.store.add_audit(
            app.state.config.actor,
            "session.pause",
            session_id,
            f"status={status}",
        )
        return PauseResponse(status=status)

    @app.post(
        "/sessions/{session_id}/resume",
        response_model=ResumeResponse,
        dependencies=secure,
    )
    async def resume_session(session_id: str) -> ResumeResponse:
        """Continue a paused drive from its kept LoopState."""
        _get_session(app, session_id)
        try:
            app.state.service.resume_session(session_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        app.state.store.add_audit(
            app.state.config.actor,
            "session.resume",
            session_id,
            "resumed",
        )
        return ResumeResponse()

    @app.post(
        "/sessions/{session_id}/steer",
        response_model=SteerResponse,
        dependencies=secure,
    )
    async def steer(session_id: str, request: SteerRequest) -> SteerResponse:
        """Queue an operator message: a user turn at the next step boundary."""
        _get_session(app, session_id)
        try:
            app.state.service.queue_message(session_id, request.text)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        app.state.store.add_audit(
            app.state.config.actor,
            "session.steer",
            session_id,
            "queued",
        )
        return SteerResponse()

    @app.post(
        "/sessions/{session_id}/rewind",
        response_model=RewindResponse,
        dependencies=secure,
    )
    def rewind(session_id: str) -> RewindResponse:
        """Cut the transcript to the last user turn and restart the drive.

        Deliberately a ``def`` handler: the drive stop blocks up to 30 s in
        ``future.result`` and must not run on the event loop, where it would
        freeze every other request (and every SSE stream) of every session.
        """
        _get_session(app, session_id)
        try:
            status = app.state.service.rewind_session(session_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        app.state.store.add_audit(
            app.state.config.actor,
            "session.rewind",
            session_id,
            "rewound to the last user turn",
        )
        return RewindResponse(status=status)

    @app.patch(
        "/sessions/{session_id}/hitl",
        response_model=HitlToggleResponse,
        dependencies=secure,
    )
    async def set_hitl_profile(session_id: str, request: HitlToggleRequest) -> HitlToggleResponse:
        """Switch the HITL preset of an Auto session (spec §3.2).

        The fact is written immediately and a running drive reads it at every
        step boundary, so the switch applies from the next step. Explore runs
        the free preset by definition: there is nothing to toggle, so the call
        is refused instead of silently ignored.
        """
        session = _get_session(app, session_id)
        agent_mode = _agent_mode_of(session)
        if agent_mode == "explore":
            raise HTTPException(
                status_code=400,
                detail=(
                    "explore sessions run the free HITL profile; "
                    "the toggle applies to Auto sessions"
                ),
            )
        app.state.store.set_fact(session_id, "hitl_profile", {"profile": request.profile})
        app.state.store.add_audit(
            app.state.config.actor,
            "session.hitl",
            session_id,
            f"profile={request.profile}",
        )
        return HitlToggleResponse(
            session_id=session_id,
            agent_mode=agent_mode,
            hitl_profile=request.profile,
        )

    # -- goals / todos / schedules (Task 6a, spec §2.4) -----------------------

    @app.post("/sessions/{session_id}/goal", response_model=GoalView, dependencies=secure)
    async def set_goal(session_id: str, request: GoalRequest) -> GoalView:
        """Start (or re-arm) the session's one active goal (the round budget resets)."""
        _get_session(app, session_id)
        try:
            goal = goals.set_active(app.state.store, session_id, request.objective)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        app.state.store.add_audit(
            app.state.config.actor, "session.goal", session_id, request.objective[:200]
        )
        return GoalView(**goal)

    @app.get("/sessions/{session_id}/goal", response_model=GoalView | None, dependencies=secure)
    async def get_goal(session_id: str) -> GoalView | None:
        """The session's goal, or null when it has none."""
        _get_session(app, session_id)
        goal = goals.get_goal(app.state.store, session_id)
        return GoalView(**goal) if goal else None

    @app.post(
        "/sessions/{session_id}/goal/close",
        response_model=GoalCloseResponse,
        dependencies=secure,
    )
    async def close_goal(session_id: str) -> GoalCloseResponse:
        """Close the goal: the round-driver stops at the next terminal point."""
        _get_session(app, session_id)
        try:
            goals.close(app.state.store, session_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        app.state.store.add_audit(app.state.config.actor, "session.goal_close", session_id)
        return GoalCloseResponse()

    @app.post(
        "/sessions/{session_id}/goal/pause",
        response_model=GoalView,
        dependencies=secure,
    )
    async def pause_goal(session_id: str) -> GoalView:
        """Pause the goal: no new round starts, the drive stops at the boundary."""
        _get_session(app, session_id)
        try:
            goal = goals.pause(app.state.store, session_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        # Stop the current drive at its next step boundary. A session that is
        # not running needs no interruption: the paused phase alone stops the
        # next automatic round.
        with contextlib.suppress(ValueError):
            app.state.service.pause_session(session_id)
        app.state.store.add_audit(app.state.config.actor, "session.goal_pause", session_id)
        return GoalView(**goal)

    @app.post(
        "/sessions/{session_id}/goal/resume",
        response_model=GoalView,
        dependencies=secure,
    )
    async def resume_goal(session_id: str) -> GoalView:
        """Re-arm a paused goal: the round-driver continues from the next round."""
        _get_session(app, session_id)
        try:
            goal = goals.resume(app.state.store, session_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        app.state.store.add_audit(app.state.config.actor, "session.goal_resume", session_id)
        return GoalView(**goal)

    @app.get("/sessions/{session_id}/todos", response_model=TodosResponse, dependencies=secure)
    async def get_todos(session_id: str) -> TodosResponse:
        """The todo list the agent keeps in the todo_state fact."""
        _get_session(app, session_id)
        stored = app.state.store.get_fact(session_id, "todo_state") or {}
        items = [
            TodoItemView(text=str(item.get("text", "")), status=str(item.get("status", "pending")))
            for item in (stored.get("items") or [])
            if isinstance(item, dict)
        ]
        return TodosResponse(items=items)

    @app.get("/events/global", dependencies=secure)
    async def global_events() -> StreamingResponse:
        """SSE stream of inbox-worthy events across every session.

        The inbox badge used to poll every 20 seconds, so an operator learned
        about a paused gate up to 20 s late. The stream never replays a journal
        it never opened: it carries the kinds that change the badge
        (hitl_pending, hitl_resolved, done, error, verdict) from this process's
        live queue AND from a poll of the shared store, so a gate opened by the
        worker process arrives within one poll interval. A client that missed a
        frame simply refetches the inbox.
        """
        bus = app.state.service.events

        def sse() -> Iterator[str]:
            yield "retry: 3000\n\n"
            for event in bus.stream_global():
                if event is None:
                    yield ": keep-alive\n\n"
                else:
                    yield format_sse(event, epoch=bus.epoch)

        return StreamingResponse(
            sse(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "X-Event-Epoch": bus.epoch,
            },
        )

    @app.get("/sessions/{session_id}/events", dependencies=secure)
    async def session_events(
        session_id: str,
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
        # SQLite binds 64-bit integers; anything larger is a 500, not a 422.
        after: int | None = Query(default=None, ge=0, le=MAX_SEQ),
    ) -> StreamingResponse:
        """SSE stream of session events (WP3, §8).

        Replay first: stored events with ``seq > Last-Event-ID`` (the header
        carries the last ``id:`` the client saw; missing/invalid → full
        replay). Then live events from the hybrid bus
        ([loom/server/events.py](loom/server/events.py)); keep-alive comments
        every ~15 s when nothing arrives. The stream ends once the session
        reaches a terminal status (``done``/``failed``/``cancelled``/``refused``)
        and all events are delivered. Every frame carries the bus epoch; a
        cursor whose next seq is gone opens the stream with a synthetic
        ``replay_gap`` event so the client refetches a snapshot.
        """
        _get_session(app, session_id)  # 404 for unknown sessions
        # ``?after=`` is the explicit cursor (the SPA reconnects by seq);
        # ``Last-Event-ID`` is what a native EventSource replays. Explicit wins.
        if after is not None:
            after_seq = after
        else:
            try:
                # The header is as untrusted as the query parameter: a value
                # above SQLite's integer range would be a 500 on the stream.
                after_seq = min(max(0, int(last_event_id or 0)), MAX_SEQ)
            except ValueError:
                after_seq = 0

        bus = app.state.service.events

        def sse() -> Iterator[str]:
            yield "retry: 3000\n\n"

            def is_terminal() -> bool:
                session = app.state.store.get_session(session_id)
                return (session or {}).get("status") in {
                    "done",
                    "failed",
                    "cancelled",
                    # A refusal is terminal too (M1): its stream must close
                    # instead of idling until the client gives up.
                    "refused",
                }

            for event in bus.stream(session_id, after_seq=after_seq, stop=is_terminal):
                if event is None:
                    yield ": keep-alive\n\n"
                else:
                    yield format_sse(event, epoch=bus.epoch)

        return StreamingResponse(
            sse(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                # The epoch a client compares its last stream against: a new
                # value means the process restarted and the cursor is stale.
                "X-Event-Epoch": bus.epoch,
            },
        )

    # -- HITL (Этап 1) ---------------------------------------------------------

    @app.get("/sessions/{session_id}/pending", dependencies=secure)
    async def pending(session_id: str) -> dict:
        _get_session(app, session_id)
        pending = app.state.store.get_pending(session_id)
        if pending is not None:
            pending = dict(pending)
            # Enrich with the parsed content of what is being approved (WP2)
            # and with the kind of interaction the human is asked for (D10).
            with contextlib.suppress(TypeError, json.JSONDecodeError):
                pending["content"] = json.loads(pending["content"])
            pending["interaction_type"] = interaction_type_of(
                pending["type"], pending.get("content")
            ).value
        return {"pending": pending}

    @app.post("/sessions/{session_id}/approve", response_model=ResumeResponse, dependencies=secure)
    async def approve(session_id: str, request: ApproveRequest) -> ResumeResponse:
        _get_session(app, session_id)
        try:
            # content may fix the human's pipeline choice (WP1 selector fallback).
            app.state.service.approve(session_id, request.type, request.content)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        app.state.store.add_audit(
            app.state.config.actor,
            "hitl.approve",
            session_id,
            f"type={request.type}",
        )
        return ResumeResponse()

    @app.post("/sessions/{session_id}/reject", response_model=ResumeResponse, dependencies=secure)
    async def reject(session_id: str, request: RejectRequest) -> ResumeResponse:
        _get_session(app, session_id)
        try:
            app.state.service.reject(session_id, request.type, request.comment)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        app.state.store.add_audit(
            app.state.config.actor,
            "hitl.reject",
            session_id,
            f"type={request.type}",
        )
        return ResumeResponse()

    # -- explicit run routes (spec section 4.10) -------------------------------

    @app.post(
        "/sessions/{session_id}/runs/{run_id}/cancel",
        response_model=RunActionResponse,
        dependencies=secure,
    )
    async def cancel_run(session_id: str, run_id: str) -> RunActionResponse:
        """Cancel one attributed run: kill it (only when confirmed) and record it.

        The durable launch record decides what can be stopped. A run whose
        process cannot be confirmed dead is refused (409) and keeps its record:
        the API never reports a live process as cancelled.
        """
        _get_session(app, session_id)
        try:
            record = app.state.service.cancel_run(session_id, run_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        app.state.store.add_audit(
            app.state.config.actor,
            "run.cancel",
            session_id,
            f"run_id={run_id}",
        )
        return RunActionResponse(
            run_id=record.run_id,
            state=record.state.value,
            verification=record.verification_state.value,
            exit_code=record.exit_code,
        )

    @app.post(
        "/sessions/{session_id}/runs/{run_id}/accept",
        response_model=RunActionResponse,
        dependencies=secure,
    )
    async def accept_run(session_id: str, run_id: str) -> RunActionResponse:
        """Accept a verified run whose exit code was lost (terminal, with actor).

        This is the only terminal transition for an unknown exit code: the run
        keeps exit code NULL and the warning event states that it is not a
        verified success.
        """
        _get_session(app, session_id)
        try:
            record = app.state.service.accept_run(session_id, run_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        app.state.store.add_audit(
            app.state.config.actor,
            "run.accept_unverified_exit",
            session_id,
            f"run_id={run_id}",
        )
        return RunActionResponse(
            run_id=record.run_id,
            state=record.state.value,
            verification=record.verification_state.value,
            exit_code=record.exit_code,
        )

    # -- report / cost (Этап 1: provenance) ------------------------------------

    @app.get("/sessions/{session_id}/report", dependencies=secure)
    async def report(session_id: str) -> Response:
        """Markdown provenance report (WP5, §12/§14.2).

        The report is read from the artifact store (``kind='report'`` row in
        the ``artifacts`` table). Honest 404 when the session has no report
        yet (no verdict was computed) — no fake success.
        """
        _get_session(app, session_id)
        artifacts: ArtifactStore = app.state.artifacts
        report_key = next(
            (
                row["minio_key"]
                for row in app.state.store.get_artifacts(session_id)
                if row["kind"] == "report"
            ),
            None,
        )
        if report_key is None or not artifacts.exists(report_key):
            raise HTTPException(
                status_code=404,
                detail=f"report for session {session_id} is not generated yet",
            )
        return Response(content=artifacts.read_bytes(report_key), media_type="text/markdown")

    @app.get("/sessions/{session_id}/cost", response_model=CostResponse, dependencies=secure)
    async def cost(session_id: str) -> CostResponse:
        """Session token-usage aggregate (WP6, plan §2 WP6; §11 ``costs`` table).

        Tokens per provider and total ``compute_seconds``. No USD is computed
        for any provider. A session without cost rows returns zeros — not an
        error.
        """
        _get_session(app, session_id)
        summary = app.state.store.get_cost_summary(session_id)
        return CostResponse(
            session_id=session_id,
            by_provider=[
                ProviderCost(llm_provider=provider, **aggregate)
                for provider, aggregate in sorted(summary["by_provider"].items())
            ],
            total_compute_seconds=summary["total_compute_seconds"],
        )

    @app.get(
        "/sessions/{session_id}/observations",
        response_model=ObservationsResponse,
        dependencies=secure,
    )
    async def observations(session_id: str) -> ObservationsResponse:
        """Agent journal and aggregates for one session (docs/agent-auto.md §8).

        Aggregates are one grouped query; the journal is returned in seq order
        so the UI can show both the scoreboard and the "why" rows.
        """
        _get_session(app, session_id)
        return ObservationsResponse(
            session_id=session_id,
            aggregates=app.state.store.decision_aggregates(session_id),
            decisions=[DecisionEntry(**row) for row in app.state.store.decisions(session_id)],
        )

    # -- batch (WP7, §9.1; queue worker — loom/queue/worker.py) ----------------

    @app.post("/batch", response_model=BatchCreated, status_code=201, dependencies=secure)
    async def post_batch(request: BatchCreateRequest) -> BatchCreated:
        """Accept a list of analysis.yaml payloads → batch_id (§9.1).

        Every payload is validated (422 on the first invalid one); sessions
        are created with ``source='batch'`` and enqueued with the batch
        priority (10). The queue worker
        ([loom/queue/worker.py](loom/queue/worker.py)) drains them.
        """
        modes: list[str] = []
        pipelines: list[str | None] = []
        for analysis_yaml in request.analysis_yamls:
            analysis = _parse_analysis_yaml(analysis_yaml)  # 422 on invalid input
            try:
                validate_analysis_inputs(app.state.config, analysis.inputs)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            # A manifest with an explicit pipeline is a reproduce batch; a
            # pipeline: null entry stays exploratory (the selector runs).
            modes.append("reproduce" if analysis.pipeline else "explore")
            pipelines.append(analysis.pipeline)
        batch = create_batch(
            app.state.store,
            request.analysis_yamls,
            modes=modes,
            pipelines=pipelines,
            actor=app.state.config.actor,
        )
        app.state.store.add_audit(
            app.state.config.actor,
            "batch.create",
            None,
            f"batch_id={batch.batch_id} count={len(batch.session_ids)}",
        )
        return BatchCreated(batch_id=batch.batch_id, session_ids=batch.session_ids)

    @app.get("/batch/{batch_id}", response_model=BatchStatusResponse, dependencies=secure)
    async def get_batch_status(batch_id: str) -> BatchStatusResponse:
        """Batch aggregate: counts per lifecycle status (§9.1)."""
        summary = batch_summary(app.state.store, batch_id)
        if summary is None:
            raise HTTPException(status_code=404, detail=f"unknown batch: {batch_id}")
        return BatchStatusResponse(**summary)

    @app.get("/batch/{batch_id}/items", response_model=BatchItemsResponse, dependencies=secure)
    async def get_batch_items(batch_id: str) -> BatchItemsResponse:
        """Batch elements with their session ids and statuses (§9.1)."""
        items = list_batch_items(app.state.store, batch_id)
        if items is None:
            raise HTTPException(status_code=404, detail=f"unknown batch: {batch_id}")
        return BatchItemsResponse(
            batch_id=batch_id,
            items=[BatchItemModel(session_id=i.session_id, status=i.status) for i in items],
        )

    @app.post("/batch/{batch_id}/cancel", response_model=BatchCancelResponse, dependencies=secure)
    async def post_batch_cancel(batch_id: str) -> BatchCancelResponse:
        """Cancel the unfinished elements of a batch (§9.1).

        Pending → cancelled (dequeued); running → SIGTERM to the live
        Nextflow process; waiting_hitl → cancelled. Terminal elements are
        left untouched.
        """
        result = cancel_batch(app.state.store, app.state.service, batch_id)
        if result is None:
            raise HTTPException(status_code=404, detail=f"unknown batch: {batch_id}")
        return BatchCancelResponse(**result)

    # -- explore facts / support matrix (docs/pilot.md §5) --------------------

    @app.get("/sessions/{session_id}/facts", dependencies=secure)
    async def get_session_facts(session_id: str) -> dict[str, Any]:
        """Every explore fact stored for a session (profile, decision, verification)."""
        _get_session(app, session_id)
        return {"session_id": session_id, "facts": app.state.store.get_facts(session_id)}

    @app.get("/sessions/{session_id}/report/explore", dependencies=secure)
    async def get_explore_report(session_id: str) -> Response:
        """Render the five explore sections from the facts stored on the session.

        404 until the intake/decision/verification layers have written their
        facts: an empty report would look like a passing one.
        """
        _get_session(app, session_id)
        facts = app.state.store.get_facts(session_id)
        if "data_profile" not in facts or "decision" not in facts:
            raise HTTPException(
                status_code=404,
                detail="this session has no explore facts (profile/decision) yet",
            )
        try:
            profile = DataProfile.model_validate(facts["data_profile"])
            decision = Decision.model_validate(facts["decision"])
            reference = (
                ReferenceChoice.model_validate(facts["reference"])
                if facts.get("reference")
                else None
            )
            verification = (
                Verification.model_validate(facts["verification"])
                if facts.get("verification")
                else None
            )
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=f"invalid explore facts: {exc}") from exc
        text = render_explore_report(
            session_id=session_id,
            profile=profile,
            decision=decision,
            reference=reference,
            verification=verification,
        )
        return Response(content=text, media_type="text/markdown")

    @app.get("/sessions/{session_id}/report/research", dependencies=secure)
    async def get_research_report(session_id: str) -> Response:
        """Render the Explore research report from the session's corpus (§10).

        Every statement comes from a typed corpus entity, so the report cites
        only what the session attached. 404 until at least one entity exists:
        an empty report would look like a finished literature review.
        """
        session = _get_session(app, session_id)
        corpus = SqliteCorpusStore(app.state.store).by_session(session_id)
        if not corpus:
            raise HTTPException(
                status_code=404,
                detail="this session has no corpus entities yet",
            )
        artifacts = [
            {
                "path": entity.payload.get("artifact_path"),
                "sha256": entity.payload.get("sha256"),
            }
            for entity in corpus
            if entity.kind == "algorithm"
        ]
        text = render_research_report(
            session_id=session_id,
            question=str(session.get("task_text") or ""),
            corpus=corpus,
            artifacts=artifacts,
            journal_steps=app.state.store.decisions(session_id),
        )
        return Response(content=text, media_type="text/markdown")

    @app.get("/support/matrix", dependencies=secure)
    async def get_support_matrix(status: str | None = None) -> dict[str, Any]:
        """Validated/experimental (pipeline, organism pack, data kind) rows.

        Read-only by design (docs/pilot.md B3, acceptance F): the write endpoint
        was removed, and rows are only ever seeded by tests until immutable
        attestations exist.
        """
        if status is not None and status not in {"experimental", "validated"}:
            raise HTTPException(
                status_code=422, detail="status must be 'experimental' or 'validated'"
            )
        return {"items": app.state.store.list_validations(status=status)}

    # -- research topics (spec §4.1) -----------------------------------------

    @app.post("/corpus/topics", response_model=TopicView, status_code=201, dependencies=secure)
    async def create_research_topic(request: TopicCreateRequest) -> TopicView:
        """Create a research topic: the shell around a series of sessions."""
        try:
            topic = corpus_topics.create_topic(app.state.store, request.title, request.question)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return TopicView(
            id=topic.id,
            title=topic.title,
            question=topic.question,
            created_at=topic.created_at,
        )

    @app.get("/corpus/topics", response_model=TopicListResponse, dependencies=secure)
    async def list_research_topics() -> TopicListResponse:
        """Topics with the accumulated corpus counters the Explore home shows."""
        return TopicListResponse(
            topics=[
                TopicSummary.model_validate(item)
                for item in corpus_topics.list_topics(app.state.store)
            ]
        )

    @app.get(
        "/corpus/topics/{topic_id}/entities",
        response_model=TopicEntitiesResponse,
        dependencies=secure,
    )
    async def list_topic_entities(topic_id: str, kind: str | None = None) -> TopicEntitiesResponse:
        """Union of the corpora of the topic's sessions and its own attachments."""
        store = app.state.store
        if corpus_topics.get_topic(store, topic_id) is None:
            raise HTTPException(status_code=404, detail=f"unknown topic: {topic_id}")
        if kind is not None and kind not in ENTITY_MODELS:
            raise HTTPException(status_code=422, detail=f"unknown corpus kind: {kind}")
        entities = corpus_topics.topic_corpus(SqliteCorpusStore(store), store, topic_id)
        return TopicEntitiesResponse(
            topic_id=topic_id,
            entities=[
                CorpusEntityView(
                    id=entity.id,
                    kind=entity.kind,
                    topic_id=entity.topic_id,
                    session_id=entity.session_id,
                    created_at=entity.created_at,
                    payload=entity.payload,
                )
                for entity in entities
                if kind is None or entity.kind == kind
            ],
        )

    @app.get(
        "/sessions/{session_id}/corpus",
        response_model=SessionEntitiesResponse,
        dependencies=secure,
    )
    async def list_session_corpus(
        session_id: str, kind: str | None = None
    ) -> SessionEntitiesResponse:
        """The research memory of one session: what it already attached, newest last.

        The Explore panel renders this instead of the topic union: a session's
        own corpus is what its report cites (§8.1), and a kind filter is the
        same one the topic view accepts.
        """
        _get_session(app, session_id)
        if kind is not None and kind not in ENTITY_MODELS:
            raise HTTPException(status_code=422, detail=f"unknown corpus kind: {kind}")
        entities = list_entities(app.state.store, session_id=session_id, kind=kind)
        return SessionEntitiesResponse(
            session_id=session_id,
            entities=[
                CorpusEntityView(
                    id=entity["id"],
                    kind=entity["kind"],
                    topic_id=entity["topic_id"],
                    session_id=entity["session_id"],
                    created_at=entity["created_at"],
                    payload=entity["payload"],
                )
                for entity in entities
            ],
        )

    @app.post(
        "/sessions/{session_id}/topic",
        response_model=SessionTopicView,
        dependencies=secure,
    )
    async def attach_session_topic(
        session_id: str, request: SessionTopicRequest
    ) -> SessionTopicView:
        """Point a session at a research topic (an append-only session fact)."""
        _get_session(app, session_id)
        try:
            corpus_topics.set_session_topic(app.state.store, session_id, request.topic_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return SessionTopicView(session_id=session_id, topic_id=request.topic_id)

    # -- promotion: the one mandatory human decision of the loop (§11) --------

    @app.get(
        "/corpus/promotions",
        response_model=PromotionListResponse,
        dependencies=secure,
    )
    async def list_corpus_promotions(
        session_id: str | None = None,
        status: str | None = "pending",
    ) -> PromotionListResponse:
        """The promotions waiting for a human, for one session by default.

        The agent's promote tool only proposes; this is the queue the session
        panel renders so the human decides from the research screen instead of
        calling the approval endpoint by hand.
        """
        rows = list_proposals(app.state.store, session_id=session_id, status=status or None)
        return PromotionListResponse(items=[PromotionView(**row.as_dict()) for row in rows])

    @app.post(
        "/corpus/promote/{proposal_id}/approve",
        response_model=PromoteApproveResponse,
        dependencies=secure,
    )
    async def approve_corpus_promotion(proposal_id: str) -> PromoteApproveResponse:
        """Approve a pending promotion: write the skill/manifest and its provenance.

        The agent's ``promote`` tool only proposes. This endpoint is the human
        gate: it writes the target file and one ``promote.approve`` audit event
        naming the algorithm, its sha256, the experiment notes it produced, the
        session/step and who approved it when. An unapproved algorithm is never
        removed from the corpus.
        """
        # The promoted code may live in the artifact store or in the session's
        # workspace; the approval may read those two roots and nothing else.
        promotion = get_proposal(app.state.store, proposal_id)
        workspace = (
            Path(app.state.config.artifact_root) / promotion.session_id / "workspace"
            if promotion is not None and promotion.session_id
            else None
        )
        artifact_roots: tuple[str | Path, ...] = (
            (app.state.config.artifact_root,)
            if workspace is None
            else (app.state.config.artifact_root, workspace)
        )
        try:
            result = approve_proposal(
                app.state.store,
                proposal_id,
                actor=app.state.config.actor,
                skills_root=app.state.config.skills_path,
                registry_root=app.state.config.registry_path,
                artifact_roots=artifact_roots,
            )
        except PromoteNotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PromoteStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PromoteError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(
                status_code=503, detail=f"promotion target is not writable: {exc}"
            ) from exc
        return PromoteApproveResponse(**result)

    # Registered last: the SPA fallback must only see paths the API did not
    # claim, otherwise an unknown /sessions/... would answer HTML.
    install_spa(app, Path(app.state.config.webapp_dist))

    return app
