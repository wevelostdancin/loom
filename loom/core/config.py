"""
Loom Configuration Management

Simple configuration class for centralizing common settings.
"""

import os
from dataclasses import dataclass, field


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
    work_dir: str = "./loom_work"
    max_concurrent_runs: int = 2  # лимит параллельных прогонов (§9)


#: Default LLM price list (WP6, §6 product-plan): USD per 1M tokens, blended
#: over input+output. Local Ollama models are intentionally absent (0 cost);
#: models missing from any price list default to 0 — never raise (WP6).
DEFAULT_COST_PER_MTOK: dict[str, float] = {
    "claude-sonnet-4-5": 3.0,
    "claude-3-5-sonnet-20241022": 3.0,
    "claude-haiku-4-5": 1.0,
    "gpt-4o": 2.5,
    "gpt-4o-mini": 0.15,
    "gpt-5": 1.25,
}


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

    # LLM settings (API keys still from environment)
    llm: str = "claude-sonnet-4-5"
    temperature: float = 0.7

    # HITL defaults (§4): used when analysis.yaml has no hitl section.
    # Keys: approve_pipeline_choice | approve_plan | approve_params | approve_conclusion
    hitl_defaults: dict[str, bool] = field(
        default_factory=lambda: {
            "approve_pipeline_choice": False,
            "approve_plan": False,
            "approve_params": False,
            "approve_conclusion": False,
        }
    )

    # Selector confidence threshold (WP1): below this → top-3 fallback for HITL.
    selector_confidence_threshold: float = 0.67

    # Max automatic agent retries after self-healing interventions (§13.1, WP4).
    max_agent_retries: int = 1

    # Bounded context (plan §1.1): the generate loop prunes the message
    # history deterministically — the last ``context_recent_turns`` messages
    # stay verbatim, older messages collapse to digests bounded by
    # ``context_max_observation_chars`` (no LLM summarization call).
    context_recent_turns: int = 3
    context_max_observation_chars: int = 800

    # Selector first pass (plan §1.3): 1 LLM sample by default; a valid
    # registry name is accepted directly, only a null/invalid answer
    # escalates to the full NUM_SAMPLES self-consistency vote.
    selector_first_pass_samples: int = 1

    # Pipeline registry and references
    registry_path: str = "./pipelines"
    references_path: str = "./references"

    # Durable session store (sqlite, tech-spec §11)
    db_path: str = "./loom.db"

    # Artifact storage root (WP5 LocalStore; MinIO — v1.0, §16)
    artifact_root: str = "./runs"

    # LLM price list (WP6, §6 product-plan): USD per 1M tokens, per model.
    # Local Ollama models are absent → 0; unknown models default to 0
    # (price_for_model never raises — a missing entry only under-counts).
    cost_per_mtok: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_COST_PER_MTOK))
    # Nextflow execution settings
    nextflow: NextflowConfig = field(default_factory=NextflowConfig)

    # Custom model settings (for custom LLM serving)
    base_url: str | None = None
    api_key: str | None = None  # Only for custom models, not provider API keys

    # HTTP API bearer token (audit fix #1): when set, all endpoints except
    # /health and /ready require "Authorization: Bearer <token>". None →
    # open local dev mode (no auth).
    api_token: str | None = None

    # LLM source (auto-detected if None)
    source: str | None = None

    def __post_init__(self):
        """Load any environment variable overrides if they exist."""
        # Check for environment variable overrides (optional)
        env_path = os.getenv("LOOM_PATH") or os.getenv("LOOM_DATA_PATH")
        if env_path:
            self.path = env_path
        env_timeout = os.getenv("LOOM_TIMEOUT_SECONDS")
        if env_timeout:
            self.timeout_seconds = int(env_timeout)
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
        env_base_url = os.getenv("LOOM_CUSTOM_BASE_URL")
        if env_base_url:
            self.base_url = env_base_url
        env_api_key = os.getenv("LOOM_CUSTOM_API_KEY")
        if env_api_key:
            self.api_key = env_api_key
        env_source = os.getenv("LOOM_SOURCE")
        if env_source:
            self.source = env_source
        env_artifact_root = os.getenv("LOOM_ARTIFACT_ROOT")
        if env_artifact_root:
            self.artifact_root = env_artifact_root
        env_api_token = os.getenv("LOOM_API_TOKEN")
        if env_api_token:
            self.api_token = env_api_token

    def to_dict(self) -> dict:
        """Convert config to dictionary for easy access."""
        return {
            "path": self.path,
            "timeout_seconds": self.timeout_seconds,
            "llm": self.llm,
            "temperature": self.temperature,
            "hitl_defaults": dict(self.hitl_defaults),
            "selector_confidence_threshold": self.selector_confidence_threshold,
            "selector_first_pass_samples": self.selector_first_pass_samples,
            "max_agent_retries": self.max_agent_retries,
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
            "source": self.source,
            "cost_per_mtok": dict(self.cost_per_mtok),
        }
