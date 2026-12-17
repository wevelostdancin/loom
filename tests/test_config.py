"""Tests for loom.core.config: LoomConfig defaults, LOOM_* env overrides, NextflowConfig."""

import pytest

from loom.core.config import LoomConfig, NextflowConfig


class TestLoomConfigDefaults:
    def test_defaults(self):
        config = LoomConfig()

        assert config.path == "./data"
        assert config.timeout_seconds == 600
        assert config.llm == "claude-sonnet-4-6"
        assert config.temperature == 0.7
        assert config.registry_path == "./pipelines"
        assert config.references_path == "./references"
        assert config.base_url is None
        assert config.api_key is None
        assert config.source is None

    def test_removed_biomni_fields_absent(self):
        config = LoomConfig()

        assert not hasattr(config, "use_tool_retriever")
        assert not hasattr(config, "protocols_io_access_token")
        assert not hasattr(config, "commercial_mode")

    def test_no_sandbox_enable_switch(self, monkeypatch):
        """LOOM_SANDBOX=0 is no longer an escape hatch: the sandbox is mandatory."""
        monkeypatch.setenv("LOOM_SANDBOX", "0")
        config = LoomConfig()

        assert not hasattr(config, "sandbox_enabled")
        assert "sandbox_enabled" not in config.to_dict()

    def test_wp2_fields(self):
        config = LoomConfig()

        # HITL is no longer a per-manifest configuration: the runtime gates
        # are the agent's question, an effect approval and a run recovery.
        assert config.hitl_defaults == {}

    def test_to_dict_contains_nextflow(self):
        config = LoomConfig()
        d = config.to_dict()

        assert d["registry_path"] == "./pipelines"
        assert d["nextflow"]["profile"] == "docker"
        assert d["nextflow"]["max_concurrent_runs"] == 2

    def test_to_dict_exposes_paths_and_masks_api_token(self, monkeypatch):
        """T11.1: db_path/artifact_root are exposed; the api_token secret is not."""
        # The autouse isolation fixture points the artefact root at tmp_path.
        monkeypatch.delenv("LOOM_ARTIFACT_ROOT", raising=False)
        config = LoomConfig(
            db_path="/tmp/loom.db", artifact_root="/tmp/artifacts", api_token="secret-token"
        )
        d = config.to_dict()

        assert d["db_path"] == "/tmp/loom.db"
        assert d["artifact_root"] == "/tmp/artifacts"
        assert d["api_token_set"] is True
        assert "api_token" not in d
        assert "secret-token" not in str(d)

    def test_to_dict_api_token_unset_flag(self):
        """T11.1: without a token the flag is False (not absent)."""
        d = LoomConfig().to_dict()

        assert d["api_token_set"] is False
        assert d["hitl_defaults"] == {}

    def test_to_dict_masks_api_key(self):
        """#plan-16: to_dict() never emits the raw api_key, only a presence flag."""
        config = LoomConfig(api_key="secret-key")
        d = config.to_dict()

        assert d["api_key_set"] is True
        assert "api_key" not in d
        assert "secret-key" not in str(d)

    def test_to_dict_api_key_unset_flag(self):
        """#plan-16: without a key the flag is False (not absent)."""
        d = LoomConfig().to_dict()

        assert d["api_key_set"] is False


class TestLoomConfigEnvOverrides:
    def test_backups_dir_follows_the_artifact_root(self, monkeypatch):
        """Snapshots live under <artifact_root>/backups unless pinned (§2.2.2)."""
        monkeypatch.setenv("LOOM_ARTIFACT_ROOT", "/tmp/artifacts")

        assert LoomConfig().backups_dir == "/tmp/artifacts/backups"

    def test_drain_timeout_env_override(self, monkeypatch):
        monkeypatch.setenv("LOOM_DRAIN_TIMEOUT_S", "15")

        assert LoomConfig().drain_timeout_s == 15

    def test_backups_dir_env_override_wins_over_the_artifact_root(self, monkeypatch):
        """A pinned snapshot directory is what the update pipeline uses."""
        monkeypatch.setenv("LOOM_ARTIFACT_ROOT", "/tmp/artifacts")
        monkeypatch.setenv("LOOM_BACKUPS_DIR", "/srv/loom-backups")

        assert LoomConfig().backups_dir == "/srv/loom-backups"

    def test_path_override(self, monkeypatch):
        monkeypatch.setenv("LOOM_PATH", "/custom/data")
        config = LoomConfig()

        assert config.path == "/custom/data"

    def test_agent_context_tokens_defaults_to_unknown(self):
        assert LoomConfig().agent_context_tokens == 0

    def test_agent_context_tokens_env_override(self, monkeypatch):
        monkeypatch.setenv("LOOM_AGENT_CONTEXT_TOKENS", "128000")

        assert LoomConfig().agent_context_tokens == 128_000

    def test_data_path_fallback(self, monkeypatch):
        monkeypatch.setenv("LOOM_DATA_PATH", "/fallback/data")
        config = LoomConfig()

        assert config.path == "/fallback/data"

    def test_timeout_override(self, monkeypatch):
        monkeypatch.setenv("LOOM_TIMEOUT_SECONDS", "1200")
        config = LoomConfig()

        assert config.timeout_seconds == 1200

    def test_llm_override(self, monkeypatch):
        monkeypatch.setenv("LOOM_LLM", "gpt-4o")
        config = LoomConfig()

        assert config.llm == "gpt-4o"

    def test_llm_model_fallback(self, monkeypatch):
        monkeypatch.setenv("LOOM_LLM_MODEL", "gpt-4o-mini")
        config = LoomConfig()

        assert config.llm == "gpt-4o-mini"

    def test_temperature_override(self, monkeypatch):
        monkeypatch.setenv("LOOM_TEMPERATURE", "0.2")
        config = LoomConfig()

        assert config.temperature == 0.2

    def test_registry_and_references_override(self, monkeypatch):
        monkeypatch.setenv("LOOM_REGISTRY_PATH", "/my/pipelines")
        monkeypatch.setenv("LOOM_REFERENCES_PATH", "/my/references")
        config = LoomConfig()

        assert config.registry_path == "/my/pipelines"
        assert config.references_path == "/my/references"

    def test_db_path_override(self, monkeypatch):
        """LOOM_DB_PATH points the sqlite store at the shared volume."""
        monkeypatch.setenv("LOOM_DB_PATH", "/data/loom.db")
        config = LoomConfig()

        assert config.db_path == "/data/loom.db"

    def test_custom_llm_settings_override(self, monkeypatch):
        monkeypatch.setenv("LOOM_CUSTOM_BASE_URL", "http://localhost:8000/v1")
        monkeypatch.setenv("LOOM_CUSTOM_API_KEY", "sk-test")
        monkeypatch.setenv("LOOM_SOURCE", "Custom")
        config = LoomConfig()

        assert config.base_url == "http://localhost:8000/v1"
        assert config.api_key == "sk-test"
        assert config.source == "Custom"

    def test_no_env_set_uses_defaults(self, monkeypatch):
        monkeypatch.delenv("LOOM_PATH", raising=False)
        monkeypatch.delenv("LOOM_LLM", raising=False)
        config = LoomConfig()

        assert config.path == "./data"
        assert config.llm == "claude-sonnet-4-6"

    def test_reference_policy_defaults_to_curated(self):
        config = LoomConfig()

        assert config.reference_policy == "curated"

    def test_reference_policy_tofu_override(self, monkeypatch):
        monkeypatch.setenv("LOOM_REFERENCE_POLICY", "TOFU")

        config = LoomConfig()

        assert config.reference_policy == "tofu"
        assert config.to_dict()["reference_policy"] == "tofu"

    def test_reference_policy_rejects_unknown_value(self, monkeypatch):
        import pytest

        monkeypatch.setenv("LOOM_REFERENCE_POLICY", "yolo")

        with pytest.raises(ValueError, match="LOOM_REFERENCE_POLICY"):
            LoomConfig()

    def test_setup_mode_is_off_by_default(self):
        config = LoomConfig()

        assert config.setup_allowed is False
        assert config.to_dict()["setup_allowed"] is False

    def test_setup_mode_reads_the_truthy_spellings(self, monkeypatch):
        """``LOOM_SETUP`` follows the same truthy parse as the other flags."""
        for raw in ("1", "true", "YES", " on "):
            monkeypatch.setenv("LOOM_SETUP", raw)
            assert LoomConfig().setup_allowed is True

        for raw in ("0", "false", "no", "off", ""):
            monkeypatch.setenv("LOOM_SETUP", raw)
            assert LoomConfig().setup_allowed is False


class TestAgentHardeningConfig:
    def test_effect_list_rejects_unknown_effect(self, monkeypatch):
        import pytest

        monkeypatch.setenv("LOOM_AGENT_ASK_EFFECTS", "write,teleport")

        with pytest.raises(ValueError, match="LOOM_AGENT_ASK_EFFECTS"):
            LoomConfig()

    def test_compaction_budgets_must_be_non_negative(self, monkeypatch):
        import pytest

        monkeypatch.setenv("LOOM_AGENT_COMPACT_TOKENS", "-1")

        with pytest.raises(ValueError, match="compaction budgets"):
            LoomConfig()


class TestNextflowConfig:
    def test_defaults(self):
        nf = NextflowConfig()

        assert nf.nextflow_path is None
        assert nf.profile == "docker"
        assert nf.work_dir == "./loom_work"
        assert nf.max_concurrent_runs == 2

    def test_embedded_in_loom_config(self):
        config = LoomConfig()

        assert isinstance(config.nextflow, NextflowConfig)
        assert config.nextflow.profile == "docker"
        assert config.nextflow.max_concurrent_runs == 2

    def test_custom_values(self):
        nf = NextflowConfig(
            nextflow_path="/opt/nextflow",
            profile="singularity",
            work_dir="/tmp/wf",
            max_concurrent_runs=4,
        )

        assert nf.nextflow_path == "/opt/nextflow"
        assert nf.profile == "singularity"
        assert nf.work_dir == "/tmp/wf"
        assert nf.max_concurrent_runs == 4


class TestConcurrencyEnvOverride:
    """Parallel pipeline runs are an operator lever, not a code edit."""

    def test_env_sets_the_limit(self, monkeypatch):
        monkeypatch.setenv("LOOM_MAX_CONCURRENT_RUNS", "6")

        assert LoomConfig().nextflow.max_concurrent_runs == 6

    def test_env_rejects_zero(self, monkeypatch):
        monkeypatch.setenv("LOOM_MAX_CONCURRENT_RUNS", "0")

        with pytest.raises(ValueError, match="at least 1"):
            LoomConfig()

    def test_env_rejects_a_non_integer(self, monkeypatch):
        monkeypatch.setenv("LOOM_MAX_CONCURRENT_RUNS", "many")

        with pytest.raises(ValueError, match="must be an integer"):
            LoomConfig()

    def test_unset_keeps_the_conservative_default(self, monkeypatch):
        monkeypatch.delenv("LOOM_MAX_CONCURRENT_RUNS", raising=False)

        assert LoomConfig().nextflow.max_concurrent_runs == 2
