"""Tests for loom.llm.factory.get_llm() error paths.

No real API calls are made: only validation/auto-detection errors and
missing-extra ImportErrors are exercised.
"""

import pytest

from loom.llm.factory import ALLOWED_SOURCES, get_llm

try:
    import langchain_anthropic  # noqa: F401

    HAS_LANGCHAIN_ANTHROPIC = True
except ImportError:
    HAS_LANGCHAIN_ANTHROPIC = False


class TestUnknownSource:
    def test_invalid_source_raises_value_error(self):
        with pytest.raises(ValueError, match="Invalid source"):
            get_llm(model="my-model-1", source="NotAProvider")  # type: ignore[arg-type]

    def test_unknown_source_error_lists_valid_options(self):
        with pytest.raises(ValueError, match="OpenAI.*Anthropic|Anthropic.*OpenAI"):
            get_llm(model="my-model-1", source="Bogus")  # type: ignore[arg-type]


class TestAutoDetection:
    def test_undetectable_model_raises_clear_error(self):
        with pytest.raises(ValueError, match="Unable to determine model source"):
            get_llm(model="totally-unknown-model-xyz")

    def test_azure_model_auto_detects_azure_openai(self):
        """`azure-*` routes to AzureOpenAI via detect_provider (T7.1)."""
        with pytest.raises(ImportError, match=r"loom\[llm-openai\]"):
            get_llm(model="azure-my-deployment")

    def test_gpt_oss_routes_to_ollama_not_openai(self):
        """`gpt-oss*` must hit the Ollama branch before the `gpt-` prefix (T7.1)."""
        with pytest.raises(ImportError, match=r"loom\[llm-ollama\]"):
            get_llm(model="gpt-oss-20b")

    def test_env_source_used_when_valid(self, monkeypatch):
        """LLM_SOURCE env var drives source selection without hitting the network
        only if the provider package is installed; otherwise ImportError is raised
        with the extra hint. We assert the env var is accepted by checking that we
        do NOT get the 'Unable to determine' error."""
        monkeypatch.setenv("LLM_SOURCE", "Anthropic")
        try:
            get_llm(model="totally-unknown-model-xyz")
        except ImportError as e:
            assert "loom[llm-anthropic]" in str(e)
        except Exception as e:  # noqa: BLE001 - any non-ImportError is a test failure
            pytest.fail(f"Unexpected error (env source should be accepted): {e}")
        else:
            pytest.skip(
                "langchain-anthropic installed; construction succeeded without network call"
            )

    def test_allowed_sources_contains_providers(self):
        assert {
            "OpenAI",
            "Anthropic",
            "Ollama",
            "Gemini",
            "Bedrock",
            "Groq",
            "Custom",
            "AzureOpenAI",
        } <= ALLOWED_SOURCES


class TestCustomSource:
    def test_custom_requires_base_url(self):
        """Custom branch must fail fast when base_url is missing — before any
        provider package import."""
        with pytest.raises(ValueError, match="base_url must be provided"):
            get_llm(model="my-model", source="Custom", base_url=None)

    def test_custom_with_base_url_builds_client(self):
        """ChatOpenAI construction is offline; skip if the extra is missing."""
        pytest.importorskip("langchain_openai")
        llm = get_llm(
            model="my-model", source="Custom", base_url="http://localhost:8000/v1", api_key="EMPTY"
        )

        assert llm is not None


class TestMissingExtras:
    @pytest.mark.skipif(HAS_LANGCHAIN_ANTHROPIC, reason="langchain-anthropic is installed")
    def test_anthropic_missing_extra_message(self):
        with pytest.raises(ImportError, match=r"loom\[llm-anthropic\]"):
            get_llm(model="claude-3-5-sonnet-20241022")

    def test_openai_missing_extra_message(self):
        try:
            import langchain_openai  # noqa: F401

            pytest.skip("langchain-openai is installed")
        except ImportError:
            pass
        with pytest.raises(ImportError, match=r"loom\[llm-openai\]"):
            get_llm(model="gpt-4o")

    def test_ollama_missing_extra_message(self):
        try:
            import langchain_ollama  # noqa: F401

            pytest.skip("langchain-ollama is installed")
        except ImportError:
            pass
        with pytest.raises(ImportError, match=r"loom\[llm-ollama\]"):
            get_llm(model="llama3")


class TestConfigIntegration:
    def test_config_supplies_model_and_source(self, monkeypatch):
        """Config values fill unspecified parameters; source from config avoids
        auto-detection. If the provider extra is missing we still must get the
        extra-hint ImportError, not an auto-detect failure."""
        from loom.core.config import LoomConfig

        config = LoomConfig(llm="claude-3-5-sonnet-20241022", source="Anthropic")
        try:
            get_llm(config=config)
        except ImportError as e:
            assert "loom[llm-anthropic]" in str(e)
        except Exception as e:  # noqa: BLE001 - any non-ImportError is a test failure
            pytest.fail(f"Unexpected error: {e}")
        else:
            pytest.skip(
                "langchain-anthropic installed; construction succeeded without network call"
            )
