# TODO: #plan-1 — убрать Loom Explore (corpus/литература/режим Explore) по плану
"""
Loom Configuration Management

Simple configuration class for centralizing common settings.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path

#: Extra drive workers beyond the compute concurrency: a conversation must
#: still start while every pipeline slot is busy.
#:
#: It lives in the config module, not in the server package, because the
#: queue worker needs it to decide whether to dispatch and must not import
#: ``loom.server`` to do it (2026-11-12 audit: queue -> server was the one
#: layer inversion in the package graph).
DIALOG_HEADROOM = 2

#: Modules the sandbox preloads before the audit hook is installed (spec §7.2).
#: C extensions legitimately call ``ctypes.dlopen``, so importing them inside
#: the sandbox would be indistinguishable from an escape. The set is
#: configuration (``LOOM_SANDBOX_PACKAGES``), not a guess by the model, and it
#: is recorded in provenance: an experiment must name its real environment.
DEFAULT_SANDBOX_PACKAGES: tuple[str, ...] = (
    "numpy",
    "pandas",
    "matplotlib",
    "matplotlib.pyplot",
    "scipy",
    "statsmodels",
    "sklearn",
    "seaborn",
    "networkx",
    "Bio",
    "pysam",
    "duckdb",
)


@dataclass
class NextflowConfig:
    """Configuration for Nextflow pipeline execution (tech-spec §2.5).

    Attributes:
        nextflow_path: Explicit path to the nextflow binary; if None,
            autodetect from PATH.
        profile: Nextflow profile to use ("docker" | "singularity" | "conda").
        work_dir: Nextflow work directory for intermediate files.
        max_concurrent_runs: Limit of parallel pipeline runs (queue worker).

    """

    nextflow_path: str | None = None  # if not in PATH; otherwise autodetect
    profile: str = "docker"  # docker | singularity | conda (HPC-сервер лабы)
    #: Extra nextflow.config with remote executor profiles (Slurm, cloud);
    #: passed as `nextflow -c <file> run ...`. None keeps the pipeline's own
    #: config (remote execution, Task 11).
    config_file: str | None = None
    work_dir: str = "./loom_work"
    max_concurrent_runs: int = 2  # лимит параллельных прогонов (§9)
    #: Wall-clock cap for one Nextflow run (seconds). None waits forever;
    #: the runner service fills it from LoomConfig.timeout_seconds.
    run_timeout_s: float | None = None


@dataclass
class LoomConfig:
    """Central configuration for the Loom agent.

    All settings are optional and have sensible defaults.
    API keys are still read from environment variables to maintain
    compatibility with existing .env file structure.

    Usage:
        # Create config with defaults
        config = LoomConfig()

        # Override specific settings
        config = LoomConfig(llm="gpt-4", timeout_seconds=1200)

        # Modify after creation
        config.path = "./custom_data"
    """

    # Data and execution settings
    path: str = "./data"
    timeout_seconds: int = 600

    #: Wall-clock cap for one Nextflow pipeline run (seconds). ``None`` keeps
    #: the historical behaviour (no limit): real genomic pipelines run for
    #: hours, so this is opt-in. A hung run otherwise owns its queue slot.
    run_timeout_seconds: float | None = None

    # LLM settings (API keys still from environment)
    llm: str = "claude-sonnet-4-6"
    temperature: float = 0.7

    # HITL is no longer configured per manifest: the runtime gates are the
    # agent's own question, an effect approval, a run recovery and the
    # promotion decision. The dict stays empty so old configs load and
    # /config keeps a stable shape.
    hitl_defaults: dict[str, bool] = field(default_factory=dict)

    # Bounded context (plan §1.1): the generate loop prunes the message
    # history deterministically — the last ``context_recent_turns`` messages
    # stay verbatim, older messages collapse to digests bounded by
    # ``context_max_observation_chars`` (no LLM summarization call).
    context_recent_turns: int = 3
    context_max_observation_chars: int = 800

    # Agent-only answer path (temporary TRUST/SAFETY escape hatch, §7): when
    # the model concludes that NO pipeline fits the task (an explicit
    # ``{"pipeline": null}`` answer), route the session to the plain
    # generate/execute agent loop and answer directly instead of pausing for a
    # human pipeline choice. This deliberately lets the agent answer tasks
    # outside the pipeline/bioinformatics contour; it is intended to be
    # RESTRICTED once the product decides the agent must stay inside the
    # pipeline contour (set ``LOOM_AGENT_FALLBACK=0`` or default False).
    agent_fallback_enabled: bool = True

    # Pipeline registry and references
    registry_path: str = "./pipelines"
    references_path: str = "./references"
    #: Where downloaded/extracted reference files are cached. References are
    #: verified against their sha256 before use; the cache is content-addressed
    #: so two entries never share a directory unless they share a hash.
    reference_cache_dir: str = "./.loom-references"

    # Durable session store (sqlite, tech-spec §11)
    db_path: str = "./loom.db"

    #: Built SPA directory served by ``loom serve`` at ``/`` (WP11). When the
    #: directory is absent, ``/`` answers 503 with the build command instead of
    #: pretending the UI exists; the JSON API is unaffected either way.
    webapp_dist: str = "./webapp/dist"

    #: Open the web UI in the default browser once the server is up (spec §4).
    #: ``None`` = unset: ``loom serve`` stays quiet while bare ``loom`` opens;
    #: ``LOOM_OPEN_BROWSER=0`` is the hard opt-out for server deployments.
    open_browser: bool | None = None

    # Artifact storage root (WP5 LocalStore; MinIO — v1.0, §16)
    artifact_root: str = "./runs"

    # Nextflow execution settings
    nextflow: NextflowConfig = field(default_factory=NextflowConfig)

    # Custom model settings (for custom LLM serving)
    base_url: str | None = None
    api_key: str | None = None  # Only for custom models, not provider API keys

    # HTTP API bearer token (audit fix #1): when set, all endpoints except
    # /health and /ready require "Authorization: Bearer <token>". None →
    # open local dev mode (no auth), allowed ONLY on a loopback bind: a
    # non-loopback bind without a token is refused at startup unless
    # ``allow_insecure_bind`` is explicitly set (post-review hardening, P0-1).
    api_token: str | None = None

    #: Single-user password file written by ``loom set-password`` (scrypt hash
    #: plus salt, mode 0600). When it exists, a non-loopback bind may serve the
    #: browser UI behind a password session instead of a bearer token
    #: (spec §3.2); loopback callers stay in open mode either way.
    auth_file: str = "~/.loom/auth.json"

    # Escape hatch for trusted lab networks: allow serving the API on a
    # non-loopback interface WITHOUT a token. The agent executes LLM-generated
    # Python in-process, so an unauthenticated public bind is remote code
    # execution by design — opt in deliberately (``LOOM_ALLOW_INSECURE_BIND=1``).
    allow_insecure_bind: bool = False

    # First-run setup (``LOOM_SETUP=1``): the browser creates the account, so a
    # non-loopback bind is allowed before any credential exists. The port is
    # then unauthenticated until that account is created, and completing the
    # setup window is the operator's responsibility. Off by default: without
    # it a non-loopback bind still needs a token or a password file.
    setup_allowed: bool = False

    #: Extra ``Host`` names accepted from a loopback peer
    #: (``LOOM_ALLOWED_HOSTS=loom.lab.example,box.lan``, comma-separated).
    #:
    #: Why the default is empty: a loopback caller is unauthenticated by design,
    #: so the only thing that separates "the operator's own browser" from "a
    #: page the operator happens to have open" is the request's origin. A DNS
    #: rebinding attack resolves the attacker's name to 127.0.0.1, which makes
    #: the peer loopback while the ``Host``/``Origin`` headers still name the
    #: attacker; the API therefore accepts only loopback names (``localhost``,
    #: ``127.0.0.1``, ``[::1]``, ``::1``) from a loopback peer and asks the
    #: operator to list anything else (a same-host reverse proxy, a lab DNS
    #: name). Non-loopback peers are unaffected: they authenticate anyway.
    allowed_hosts: list[str] = field(default_factory=list)

    # LLM source (auto-detected if None)
    source: str | None = None

    # -- Pilot (single-user) policy -------------------------------------------
    #: Human-readable actor recorded in sessions and the audit trail. This is
    #: NOT authentication: the pilot deployment is explicitly single-user.
    actor: str = ""

    #: Directories a browser path picker may browse. Empty → the picker is
    #: disabled and only the CLI/manifest path can name data. Compose sets
    #: LOOM_DATA_ROOTS=/data; the containment check applies to data_dir and
    #: (when the roots are explicitly configured) to absolute analysis inputs.
    data_roots: list[str] = field(default_factory=list)

    #: Browser uploads (spec §B): every session owns a directory under this
    #: root. Empty means the first data root plus ``/uploads`` when data roots
    #: are configured, otherwise ``~/.loom/uploads`` (resolved in
    #: ``__post_init__``).
    upload_root: str = ""
    #: Hard cap of one uploaded file, in megabytes; a larger body is a 413.
    upload_max_mb: int = 2048

    #: Explore's opt-in gate for ``run_plan`` (spec §5.2): off by default, so
    #: the free profile runs a plan without a forced question; ``true`` restores
    #: the operator gate for conservative deployments.
    explore_requires_pipeline_approval: bool = False

    #: Session disk caps of the free (Explore) profile: the corpus plus
    #: downloads together, and downloads alone. 0 disables a cap.
    disk_budget_mb: int = 2048
    download_limit_mb: int = 500

    #: Agent profiling (docs/agent-auto.md §3.1): measure the input folder and
    #: publish a report before the drive. Off by default.
    agent_profiling: bool = False
    #: How the agent reports: "auto" runs to the end and reports once,
    #: "manual" pauses after the profile and after every step, "explore"
    #: researches first and gates run_plan behind an approval.
    agent_mode: str = "auto"
    #: Caps of the tool-calling loop; 0 = unlimited (cost is a report, not a
    #: gate). The anti-loop guards (repeats, no-progress) always stay on.
    agent_max_steps: int = 0
    agent_max_usd: float = 0.0
    agent_max_minutes: float = 0.0
    #: Comma-separated models asked instead when the session model keeps
    #: failing (spec §2.3); empty disables the fallback chain.
    agent_model_fallback: str = ""
    #: USD per 1000 tokens used to price agent calls; 0 prices calls for free
    #: (the session cost stays a report in any case).
    agent_price_per_1k_tokens: float = 0.0
    #: Provider-view compaction (Hermes pattern): when the estimated prompt
    #: exceeds this many tokens, the middle of the history is summarized and a
    #: durable marker is appended. The transcript itself is never rewritten.
    #: 0 disables compaction.
    agent_compact_tokens: int = 48000
    #: Tail kept verbatim after compaction (tokens, estimated as chars / 4).
    agent_compact_tail_tokens: int = 8000
    #: Optional cheaper model for the summary call; empty reuses the session
    #: model.
    agent_compact_model: str = ""
    #: Safety net for the provider view: a tool result longer than this is cut
    #: on a valid boundary (JSON stays valid, text loses whole lines). The real
    #: budget is agent_tool_result_chars, which spills the full text first; this
    #: default sits above the read_file page cap so a budgeted result is never
    #: cut twice, and a pathological/legacy row is still bounded.
    agent_prune_tool_chars: int = 20000
    #: A tool result longer than this is spilled to an artifact and replaced by
    #: a preview plus a reference.
    agent_tool_result_chars: int = 12000
    #: Provider context window in tokens; 0 means unknown. When set, the
    #: tool-result budget scales with the window (loom/agent/output.py), capped
    #: by agent_tool_result_chars.
    agent_context_tokens: int = 0
    #: Comma-separated tool effects that need an operator approval before they
    #: run. Empty by default: containment (the platform sandbox, the hardline
    #: floor, the disk and step budgets) bounds an autonomous run, and an effect
    #: gate would only interrupt work the human already asked for. Set
    #: "shell,network" to ask about every command and download, or
    #: "write,shell,network" to gate file writes too. A shell command that is a
    #: plain read (ls, grep, samtools flagstat, ...) never asks even then, and the
    #: "allow for the session" choice grants a scope (a database, the workspace)
    #: instead of one exact call.
    agent_ask_effects: str = ""
    #: How long an operator approval may stay unanswered before the platform
    #: closes it itself (minutes; 0 disables the sweep). Only the two gates whose
    #: rejection is a denial the model can work around expire: an effect
    #: approval and the agent's own question. A recovery gate (an interrupted
    #: run, an unknown exit code, a QC verdict, an admission decision) records a
    #: durable fact a human must settle and never expires.
    agent_approval_timeout_minutes: int = 30
    #: Comma-separated path globs always refused (e.g. "*.env,.git/*").
    agent_deny_globs: str = ""
    #: Comma-separated path globs that skip an otherwise-required approval.
    agent_allow_globs: str = ""
    #: NCBI E-utilities credentials (optional). A key raises the rate limit;
    #: the email is sent as the polite pool identity.
    ncbi_api_key: str = ""
    ncbi_email: str = ""
    #: Public-database response cache; empty means <artifact_root>/cache/network.
    network_cache_dir: str = ""
    #: Wall-clock cap of one public-database request (seconds).
    network_timeout_s: float = 20.0
    #: Bundled skills (repository) and the operator's own skills.
    skills_path: str = "./skills"
    user_skills_path: str = "~/.loom/skills"
    #: Enable/disable state, kept outside the repository.
    skills_state_path: str = "~/.loom/skills.json"

    #: Reference trust policy (docs/pilot.md D3): "curated" allows curated and
    #: user-provided references only; "tofu" additionally offers downloads that
    #: are marked unverified. TOFU never auto-runs: the decision gate asks.
    reference_policy: str = "curated"

    # -- Sandbox (agent-generated code) --------------------------------------
    #: Run Python code in an isolated child process with an audit hook and
    #: resource limits. Disabling this is a deliberate local-only escape hatch.
    sandbox_enabled: bool = True
    #: Shell/R execution stays off unless explicitly allowed; it then runs
    #: through the platform sandbox (sandbox-exec/bwrap) or fails closed.
    sandbox_allow_shell: bool = False
    sandbox_memory_mb: int = 4096
    #: Modules preloaded in the sandbox before the audit hook (spec §7.2);
    #: comma-separated in ``LOOM_SANDBOX_PACKAGES``, which replaces the default.
    sandbox_packages: tuple[str, ...] = DEFAULT_SANDBOX_PACKAGES
    #: May agent code call ctypes and create processes? "auto" (default)
    #: trusts an OS boundary — the container backend, or the platform wrapper
    #: when it is enabled and probed — and keeps the Python-level blocks
    #: otherwise. "on"/"off" pin the decision; the sandbox policy re-reads
    #: ``LOOM_SANDBOX_NATIVE`` only when this is "auto".
    sandbox_native: str = "auto"

    #: Optional pre-flight QC gate before the main pipeline (off by default:
    #: it adds a QC run and a human decision for borderline data).
    preflight_qc: bool = False

    # -- Deployment / updates (spec §2) --------------------------------------
    #: "native" (a git checkout that can update itself) or "docker" (the
    #: container cannot rebuild itself, so the UI hides the update button).
    #: The shipped image sets ``LOOM_DEPLOY=docker`` and docker-compose.yml
    #: passes it to every service; any other container must set it itself.
    deploy_kind: str = "native"
    #: How long ``POST /system/drain`` waits for active runs before cancelling
    #: them through the normal cancel path (spec §2.2.3).
    drain_timeout_s: int = 300
    #: Where the update pipeline keeps SQLite snapshots (spec §2.2.2); empty
    #: means ``<artifact_root>/backups``.
    backups_dir: str = ""
    #: Container image whose newer digest the UI offers to install; empty means
    #: this deployment does not track one (the native `loom update` path).
    update_image: str = ""
    #: Internal URL of the updater service (`loom update-agent`); empty means
    #: no updater is deployed and the UI shows the manual host command.
    updater_url: str = ""
    #: Optional shared secret between the API and the updater service.
    updater_token: str = ""
    #: Where the updater records its phase; empty means
    #: `<artifact_root>/update-state.json`.
    update_state: str = ""
    #: How long `POST /system/update` waits for the updater before it lifts
    #: maintenance again (a failed pull must not leave the server refusing
    #: sessions until the next restart).
    update_timeout_s: int = 900

    def __post_init__(self) -> None:
        """Load any environment variable overrides if they exist."""
        # Check for environment variable overrides (optional)
        env_path = os.getenv("LOOM_PATH") or os.getenv("LOOM_DATA_PATH")
        if env_path:
            self.path = env_path
        env_timeout = os.getenv("LOOM_TIMEOUT_SECONDS")
        if env_timeout:
            self.timeout_seconds = int(env_timeout)
        env_run_timeout = os.getenv("LOOM_RUN_TIMEOUT_SECONDS")
        if env_run_timeout:
            self.run_timeout_seconds = float(env_run_timeout)
        env_llm = os.getenv("LOOM_LLM") or os.getenv("LOOM_LLM_MODEL")
        if env_llm:
            self.llm = env_llm
        env_temperature = os.getenv("LOOM_TEMPERATURE")
        if env_temperature:
            self.temperature = float(env_temperature)
        env_registry_path = os.getenv("LOOM_REGISTRY_PATH")
        if env_registry_path:
            self.registry_path = env_registry_path
        env_references_path = os.getenv("LOOM_REFERENCES_PATH")
        if env_references_path:
            self.references_path = env_references_path
        # Durable sqlite store path (audit fix: api/worker must share one DB
        # file on the mounted volume — default "./loom.db" resolves to
        # /app/loom.db in the container, not the /data volume).
        env_db_path = os.getenv("LOOM_DB_PATH")
        if env_db_path:
            self.db_path = env_db_path
        env_base_url = os.getenv("LOOM_CUSTOM_BASE_URL")
        if env_base_url:
            self.base_url = env_base_url
        env_api_key = os.getenv("LOOM_CUSTOM_API_KEY")
        if env_api_key:
            self.api_key = env_api_key
        env_source = os.getenv("LOOM_SOURCE")
        if env_source:
            self.source = env_source
        # Agent-only answer fallback (temporary, see the field doc): accept
        # the usual truthy spellings; anything else disables it.
        env_agent_fallback = os.getenv("LOOM_AGENT_FALLBACK")
        if env_agent_fallback is not None:
            self.agent_fallback_enabled = env_agent_fallback.strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }
        env_artifact_root = os.getenv("LOOM_ARTIFACT_ROOT")
        if env_artifact_root:
            self.artifact_root = env_artifact_root
        env_webapp_dist = os.getenv("LOOM_WEBAPP_DIST")
        if env_webapp_dist:
            self.webapp_dist = env_webapp_dist
        env_open_browser = os.getenv("LOOM_OPEN_BROWSER")
        if env_open_browser is not None:
            # Any explicit value is an answer: 1/true/yes/on opens, everything
            # else (0/false/no/off) keeps the browser closed (spec §4).
            self.open_browser = env_open_browser.strip().lower() in {"1", "true", "yes", "on"}
        env_api_token = os.getenv("LOOM_API_TOKEN")
        if env_api_token:
            self.api_token = env_api_token
        env_auth_file = os.getenv("LOOM_AUTH_FILE")
        if env_auth_file:
            self.auth_file = env_auth_file
        env_allowed_hosts = os.getenv("LOOM_ALLOWED_HOSTS")
        if env_allowed_hosts:
            # Comma-separated names for a loopback peer (a same-host reverse
            # proxy or a lab DNS name). Empty keeps the built-in loopback set.
            self.allowed_hosts = [
                item.strip().lower() for item in env_allowed_hosts.split(",") if item.strip()
            ]
        env_ref_cache = os.getenv("LOOM_REFERENCE_CACHE")
        if env_ref_cache:
            self.reference_cache_dir = env_ref_cache
        # Nextflow execution is configurable without touching code: a paper
        # reproduction needs a different profile (`test`, `test,docker`) and
        # the container work dir must live on the shared volume.
        env_nf_profile = os.getenv("LOOM_NEXTFLOW_PROFILE")
        if env_nf_profile:
            self.nextflow.profile = env_nf_profile
        env_nf_path = os.getenv("LOOM_NEXTFLOW_PATH")
        if env_nf_path:
            self.nextflow.nextflow_path = env_nf_path
        env_nf_work = os.getenv("LOOM_NEXTFLOW_WORK_DIR")
        if env_nf_work:
            self.nextflow.work_dir = env_nf_work
        env_nf_config = os.getenv("LOOM_NEXTFLOW_CONFIG")
        if env_nf_config:
            self.nextflow.config_file = env_nf_config
        # How many pipeline runs may be in flight at once. It is a wall-clock
        # lever, not a code decision: a host with 64 GB can run more than the
        # conservative default of two, and the OOM healing already grows a run
        # that asked for too little memory.
        env_nf_concurrency = os.getenv("LOOM_MAX_CONCURRENT_RUNS")
        if env_nf_concurrency:
            try:
                concurrency = int(env_nf_concurrency)
            except ValueError as exc:
                raise ValueError(
                    f"LOOM_MAX_CONCURRENT_RUNS must be an integer, got {env_nf_concurrency!r}"
                ) from exc
            if concurrency < 1:
                raise ValueError(f"LOOM_MAX_CONCURRENT_RUNS must be at least 1, got {concurrency}")
            self.nextflow.max_concurrent_runs = concurrency

        env_insecure_bind = os.getenv("LOOM_ALLOW_INSECURE_BIND")
        if env_insecure_bind is not None:
            self.allow_insecure_bind = env_insecure_bind.strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }

        env_setup = os.getenv("LOOM_SETUP")
        if env_setup is not None:
            self.setup_allowed = env_setup.strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }

        # -- pilot policy ------------------------------------------------------
        # Actor is attribution, not authentication: the pilot is one trusted
        # user, and the audit trail still needs a name.
        if not self.actor:
            self.actor = os.getenv("LOOM_ACTOR") or os.getenv("USER") or "pilot"
        env_roots = os.getenv("LOOM_DATA_ROOTS")
        if env_roots:
            self.data_roots = [
                part.strip()
                for part in env_roots.replace(os.pathsep, ",").split(",")
                if part.strip()
            ]
        # -- browser uploads (spec §B) -----------------------------------------
        env_upload_root = os.getenv("LOOM_UPLOAD_ROOT")
        if env_upload_root:
            self.upload_root = env_upload_root
        env_upload_max_mb = os.getenv("LOOM_UPLOAD_MAX_MB")
        if env_upload_max_mb:
            self.upload_max_mb = int(env_upload_max_mb)
        if self.upload_max_mb < 1:
            raise ValueError(f"LOOM_UPLOAD_MAX_MB must be at least 1, got {self.upload_max_mb}")
        if not self.upload_root:
            # Uploads belong to the deployment's data volume when there is one:
            # a container restart must not lose the files a session references.
            self.upload_root = (
                str(Path(self.data_roots[0]) / "uploads") if self.data_roots else "~/.loom/uploads"
            )
        env_explore_approval = os.getenv("LOOM_EXPLORE_REQUIRE_APPROVAL")
        if env_explore_approval is not None:
            self.explore_requires_pipeline_approval = env_explore_approval.strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }
        env_disk_budget = os.getenv("LOOM_AGENT_DISK_BUDGET_MB")
        if env_disk_budget:
            self.disk_budget_mb = max(0, int(env_disk_budget))
        env_download_limit = os.getenv("LOOM_AGENT_DOWNLOAD_LIMIT_MB")
        if env_download_limit:
            self.download_limit_mb = max(0, int(env_download_limit))
        env_reference_policy = os.getenv("LOOM_REFERENCE_POLICY")
        if env_reference_policy:
            policy = env_reference_policy.strip().lower()
            if policy not in {"curated", "tofu"}:
                raise ValueError(
                    "LOOM_REFERENCE_POLICY must be 'curated' or 'tofu', "
                    f"got {env_reference_policy!r}"
                )
            self.reference_policy = policy
        env_max_steps = os.getenv("LOOM_AGENT_MAX_STEPS")
        if env_max_steps:
            self.agent_max_steps = int(env_max_steps)
        env_max_usd = os.getenv("LOOM_AGENT_MAX_USD")
        if env_max_usd:
            self.agent_max_usd = float(env_max_usd)
        env_max_minutes = os.getenv("LOOM_AGENT_MAX_MINUTES")
        if env_max_minutes:
            self.agent_max_minutes = float(env_max_minutes)
        env_model_fallback = os.getenv("LOOM_AGENT_MODEL_FALLBACK")
        if env_model_fallback is not None:
            self.agent_model_fallback = env_model_fallback.strip()
        env_price = os.getenv("LOOM_AGENT_PRICE_PER_1K_TOKENS")
        if env_price:
            self.agent_price_per_1k_tokens = float(env_price)
        env_compact_tokens = os.getenv("LOOM_AGENT_COMPACT_TOKENS")
        if env_compact_tokens:
            self.agent_compact_tokens = int(env_compact_tokens)
        env_compact_tail = os.getenv("LOOM_AGENT_COMPACT_TAIL_TOKENS")
        if env_compact_tail:
            self.agent_compact_tail_tokens = int(env_compact_tail)
        env_compact_model = os.getenv("LOOM_AGENT_COMPACT_MODEL")
        if env_compact_model is not None:
            self.agent_compact_model = env_compact_model.strip()
        env_prune_chars = os.getenv("LOOM_AGENT_PRUNE_TOOL_CHARS")
        if env_prune_chars:
            self.agent_prune_tool_chars = int(env_prune_chars)
        env_tool_chars = os.getenv("LOOM_AGENT_TOOL_RESULT_CHARS")
        if env_tool_chars:
            self.agent_tool_result_chars = int(env_tool_chars)
        env_context_tokens = os.getenv("LOOM_AGENT_CONTEXT_TOKENS")
        if env_context_tokens:
            self.agent_context_tokens = int(env_context_tokens)
        env_ask_effects = os.getenv("LOOM_AGENT_ASK_EFFECTS")
        if env_ask_effects is not None:
            self.agent_ask_effects = env_ask_effects.strip()
        env_approval_timeout = os.getenv("LOOM_AGENT_APPROVAL_TIMEOUT_MIN")
        if env_approval_timeout is not None:
            self.agent_approval_timeout_minutes = int(env_approval_timeout)
        # A negative timeout is nonsense; 0 is the documented "never expire".
        self.agent_approval_timeout_minutes = max(0, int(self.agent_approval_timeout_minutes))
        env_deny_globs = os.getenv("LOOM_AGENT_DENY_GLOBS")
        if env_deny_globs is not None:
            self.agent_deny_globs = env_deny_globs.strip()
        env_allow_globs = os.getenv("LOOM_AGENT_ALLOW_GLOBS")
        if env_allow_globs is not None:
            self.agent_allow_globs = env_allow_globs.strip()
        env_ncbi_key = os.getenv("LOOM_NCBI_API_KEY") or os.getenv("NCBI_API_KEY")
        if env_ncbi_key is not None:
            self.ncbi_api_key = env_ncbi_key.strip()
        env_ncbi_email = os.getenv("LOOM_NCBI_EMAIL") or os.getenv("NCBI_EMAIL")
        if env_ncbi_email is not None:
            self.ncbi_email = env_ncbi_email.strip()
        env_network_cache = os.getenv("LOOM_NETWORK_CACHE_DIR")
        if env_network_cache is not None:
            self.network_cache_dir = env_network_cache.strip()
        env_network_timeout = os.getenv("LOOM_NETWORK_TIMEOUT_S")
        if env_network_timeout:
            self.network_timeout_s = float(env_network_timeout)
        env_skills_path = os.getenv("LOOM_SKILLS_PATH")
        if env_skills_path is not None:
            self.skills_path = env_skills_path.strip()
        env_user_skills = os.getenv("LOOM_USER_SKILLS_PATH")
        if env_user_skills is not None:
            self.user_skills_path = env_user_skills.strip()
        env_skills_state = os.getenv("LOOM_SKILLS_STATE")
        if env_skills_state is not None:
            self.skills_state_path = env_skills_state.strip()
        env_agent_profiling = os.getenv("LOOM_AGENT_PROFILING")
        if env_agent_profiling is not None:
            self.agent_profiling = env_agent_profiling.strip().lower() not in {
                "0",
                "false",
                "no",
                "off",
            }
        env_agent_mode = os.getenv("LOOM_AGENT_MODE")
        if env_agent_mode:
            agent_mode = env_agent_mode.strip().lower()
            if agent_mode not in {"auto", "manual", "explore"}:
                raise ValueError(
                    f"LOOM_AGENT_MODE must be 'auto', 'manual' or 'explore', got {env_agent_mode!r}"
                )
            self.agent_mode = agent_mode
        env_sandbox = os.getenv("LOOM_SANDBOX")
        if env_sandbox is not None:
            self.sandbox_enabled = env_sandbox.strip().lower() not in {"0", "false", "no", "off"}
        env_shell = os.getenv("LOOM_SANDBOX_ALLOW_SHELL")
        if env_shell is not None:
            self.sandbox_allow_shell = env_shell.strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }
        env_sandbox_mem = os.getenv("LOOM_SANDBOX_MEMORY_MB")
        if env_sandbox_mem:
            self.sandbox_memory_mb = int(env_sandbox_mem)
        env_sandbox_packages = os.getenv("LOOM_SANDBOX_PACKAGES")
        if env_sandbox_packages is not None:
            self.sandbox_packages = tuple(
                item.strip() for item in env_sandbox_packages.split(",") if item.strip()
            )
        env_sandbox_native = os.getenv("LOOM_SANDBOX_NATIVE")
        if env_sandbox_native is not None:
            self.sandbox_native = env_sandbox_native
        # A typo here would silently pick an isolation mode; refuse it at
        # config load, where the operator still sees the message.
        self.sandbox_native = self.sandbox_native.strip().lower()
        if self.sandbox_native not in {"auto", "on", "off"}:
            raise ValueError(
                f"LOOM_SANDBOX_NATIVE must be 'auto', 'on' or 'off', got {self.sandbox_native!r}"
            )
        env_preflight_qc = os.getenv("LOOM_PREFLIGHT_QC")
        if env_preflight_qc is not None:
            self.preflight_qc = env_preflight_qc.strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }
        env_deploy = os.getenv("LOOM_DEPLOY")
        if env_deploy:
            deploy_kind = env_deploy.strip().lower()
            if deploy_kind not in {"native", "docker"}:
                raise ValueError(f"LOOM_DEPLOY must be 'native' or 'docker', got {env_deploy!r}")
            self.deploy_kind = deploy_kind
        env_drain_timeout = os.getenv("LOOM_DRAIN_TIMEOUT_S")
        if env_drain_timeout:
            self.drain_timeout_s = int(env_drain_timeout)
        env_backups_dir = os.getenv("LOOM_BACKUPS_DIR")
        if env_backups_dir:
            self.backups_dir = env_backups_dir
        # The snapshot directory follows the artifact root unless pinned, and
        # the artifact root itself may have come from the environment above.
        if not self.backups_dir:
            self.backups_dir = str(Path(self.artifact_root) / "backups")
        # Docker self-update (spec §2.2, 2026-11-13): the image to track, the
        # internal updater service and its shared secret. Empty values keep the
        # host-side workflow and make the UI explain it instead of guessing.
        env_update_image = os.getenv("LOOM_UPDATE_IMAGE")
        if env_update_image:
            self.update_image = env_update_image.strip()
        env_updater_url = os.getenv("LOOM_UPDATER_URL")
        if env_updater_url:
            self.updater_url = env_updater_url.strip().rstrip("/")
        env_updater_token = os.getenv("LOOM_UPDATER_TOKEN")
        if env_updater_token:
            self.updater_token = env_updater_token.strip()
        env_update_state = os.getenv("LOOM_UPDATE_STATE")
        if env_update_state:
            self.update_state = env_update_state.strip()
        env_update_timeout = os.getenv("LOOM_UPDATE_TIMEOUT_S")
        if env_update_timeout:
            self.update_timeout_s = int(env_update_timeout)
        if not self.update_state:
            self.update_state = str(Path(self.artifact_root) / "update-state.json")
        # Fail at config load, not mid-session: a typo in the effect list would
        # otherwise turn every agent session into a startup error.
        effects = {"read", "write", "compute", "network", "shell"}
        unknown = [
            value.strip()
            for value in self.agent_ask_effects.split(",")
            if value.strip() and value.strip() not in effects
        ]
        if unknown:
            raise ValueError(
                "LOOM_AGENT_ASK_EFFECTS has unknown effects "
                f"{unknown}; expected a subset of {sorted(effects)}"
            )
        if self.agent_compact_tokens < 0 or self.agent_compact_tail_tokens < 0:
            raise ValueError("agent compaction budgets must be non-negative")

    def to_dict(self) -> dict:
        """Convert config to dictionary for easy access."""
        return {
            "path": self.path,
            "timeout_seconds": self.timeout_seconds,
            "llm": self.llm,
            "temperature": self.temperature,
            "hitl_defaults": dict(self.hitl_defaults),
            "context_recent_turns": self.context_recent_turns,
            "context_max_observation_chars": self.context_max_observation_chars,
            "registry_path": self.registry_path,
            "references_path": self.references_path,
            "db_path": self.db_path,
            "artifact_root": self.artifact_root,
            "nextflow": {
                "nextflow_path": self.nextflow.nextflow_path,
                "profile": self.nextflow.profile,
                "work_dir": self.nextflow.work_dir,
                "max_concurrent_runs": self.nextflow.max_concurrent_runs,
            },
            "base_url": self.base_url,
            "api_key": self.api_key,
            # T11.1: the raw api_token secret is never emitted — only whether
            # one is configured.
            "api_token_set": self.api_token is not None,
            "allow_insecure_bind": self.allow_insecure_bind,
            "setup_allowed": self.setup_allowed,
            "source": self.source,
            "actor": self.actor,
            "data_roots": list(self.data_roots),
            "upload_root": self.upload_root,
            "upload_max_mb": self.upload_max_mb,
            "explore_requires_pipeline_approval": self.explore_requires_pipeline_approval,
            "disk_budget_mb": self.disk_budget_mb,
            "download_limit_mb": self.download_limit_mb,
            "agent_profiling": self.agent_profiling,
            "agent_max_steps": self.agent_max_steps,
            "agent_max_usd": self.agent_max_usd,
            "agent_max_minutes": self.agent_max_minutes,
            "agent_model_fallback": self.agent_model_fallback,
            "agent_price_per_1k_tokens": self.agent_price_per_1k_tokens,
            "agent_compact_tokens": self.agent_compact_tokens,
            "agent_compact_tail_tokens": self.agent_compact_tail_tokens,
            "agent_compact_model": self.agent_compact_model,
            "agent_prune_tool_chars": self.agent_prune_tool_chars,
            "agent_tool_result_chars": self.agent_tool_result_chars,
            "agent_context_tokens": self.agent_context_tokens,
            "agent_ask_effects": self.agent_ask_effects,
            "agent_approval_timeout_minutes": self.agent_approval_timeout_minutes,
            "agent_deny_globs": self.agent_deny_globs,
            "agent_allow_globs": self.agent_allow_globs,
            "agent_mode": self.agent_mode,
            "reference_policy": self.reference_policy,
            "sandbox_enabled": self.sandbox_enabled,
            "sandbox_allow_shell": self.sandbox_allow_shell,
            "sandbox_memory_mb": self.sandbox_memory_mb,
            "sandbox_packages": list(self.sandbox_packages),
            "sandbox_native": self.sandbox_native,
            "preflight_qc": self.preflight_qc,
            "deploy_kind": self.deploy_kind,
            "update_image": self.update_image,
            "updater_url": self.updater_url,
            # Never emit the secret itself, only whether one is configured.
            "updater_token_set": bool(self.updater_token),
            "update_state": self.update_state,
            "update_timeout_s": self.update_timeout_s,
        }
