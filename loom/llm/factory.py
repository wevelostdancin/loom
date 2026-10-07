"""LLM factory: create LangChain chat model instances for supported providers.

Providers are imported lazily so that the core package works without any
LLM extras installed; missing extras raise a clear ImportError pointing at
the corresponding `loom[llm-*]` extra.
"""

import logging
import os
from typing import TYPE_CHECKING, Literal, Optional

from langchain_core.language_models.chat_models import BaseChatModel

from loom.llm.cost import detect_provider

if TYPE_CHECKING:
    from loom.core.config import LoomConfig

logger = logging.getLogger(__name__)

SourceType = Literal[
    "OpenAI", "AzureOpenAI", "Anthropic", "Ollama", "Gemini", "Bedrock", "Groq", "Custom"
]
ALLOWED_SOURCES: set[str] = set(SourceType.__args__)


def get_llm(
    model: str | None = None,
    temperature: float | None = None,
    stop_sequences: list[str] | None = None,
    source: SourceType | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    config: Optional["LoomConfig"] = None,
) -> BaseChatModel:
    """
    Get a language model instance based on the specified model name and source.
    This function supports models from OpenAI, Azure OpenAI, Anthropic, Ollama, Gemini, Bedrock, Groq, and custom model serving.
    Args:
        model (str): The model name to use
        temperature (float): Temperature setting for generation
        stop_sequences (list): Sequences that will stop generation
        source (str): Source provider: "OpenAI", "AzureOpenAI", "Anthropic", "Ollama", "Gemini", "Bedrock", "Groq", or "Custom"
                      If None, will attempt to auto-detect from model name
        base_url (str): The base URL for custom model serving (e.g., "http://localhost:8000/v1"), default is None
        api_key (str): The API key for the custom llm
        config (LoomConfig): Optional configuration object. If provided, unspecified parameters will use config values
    """
    # Use config values for any unspecified parameters
    if config is not None:
        if model is None:
            model = config.llm
        if temperature is None:
            temperature = config.temperature
        if source is None:
            source = config.source
        if base_url is None:
            base_url = config.base_url
        if api_key is None:
            api_key = config.api_key or "EMPTY"

    # Use defaults if still not specified
    if model is None:
        model = "claude-3-5-sonnet-20241022"
    if temperature is None:
        temperature = 0.7
    if api_key is None:
        api_key = "EMPTY"
    # Auto-detect source from model name if not specified
    if source is None:
        env_source = os.getenv("LLM_SOURCE")
        if env_source in ALLOWED_SOURCES:
            source = env_source
        else:
            # Single source of truth for the model-name prefix chain (T7.1):
            # detect_provider returns "Ollama" both for gpt-oss and for unknown
            # names, so gpt-oss is matched explicitly and unknown names fall
            # through to the Custom/Bedrock branches below.
            detected = detect_provider(model)
            if detected != "Ollama" or model.startswith("gpt-oss"):
                source = detected
            elif base_url is not None:
                source = "Custom"
            elif "/" in model or any(
                name in model.lower()
                for name in [
                    "llama",
                    "mistral",
                    "qwen",
                    "gemma",
                    "phi",
                    "dolphin",
                    "orca",
                    "vicuna",
                    "deepseek",
                ]
            ):
                source = "Ollama"
            elif model.startswith(
                (
                    "anthropic.claude-",
                    "amazon.titan-",
                    "meta.llama-",
                    "mistral.",
                    "cohere.",
                    "ai21.",
                    "us.",
                )
            ):
                source = "Bedrock"
            else:
                raise ValueError(
                    "Unable to determine model source. Please specify 'source' parameter."
                )

    # Create appropriate model based on source
    if source == "OpenAI":
        try:
            from langchain_openai import ChatOpenAI
        except ImportError as e:
            raise ImportError(
                "langchain-openai package is required for OpenAI models. Install with: pip install 'loom[llm-openai]'"
            ) from e
        # Newer OpenAI models (e.g., gpt-5-*) require the Responses API and may reject
        # legacy Chat Completions parameters like `stop`. Force Responses API when
        # using gpt-5 models to avoid 400 errors such as: "Unsupported parameter: 'stop'".
        use_responses = model.startswith("gpt-5")

        if use_responses:
            # Define a minimal subclass that drops the `stop` field when using the
            # Responses API, since certain models (gpt-5-*) reject it entirely.
            class _ChatOpenAIResponsesNoStop(ChatOpenAI):
                def _get_request_payload(self, input_, *, stop=None, **kwargs):  # type: ignore[override]
                    payload = super()._get_request_payload(input_, stop=stop, **kwargs)
                    try:
                        # If this call will use the Responses API, drop `stop` to avoid 400s.
                        if hasattr(self, "_use_responses_api") and self._use_responses_api(payload):  # type: ignore[attr-defined]
                            payload.pop("stop", None)
                            # Also drop temperature for gpt-5 models as they only support default value
                            payload.pop("temperature", None)
                    except Exception:  # noqa: BLE001 - conservative fallback by design
                        # Be conservative: if anything goes wrong, still remove `stop` and `temperature`.
                        payload.pop("stop", None)
                        payload.pop("temperature", None)
                    return payload

            return _ChatOpenAIResponsesNoStop(
                model=model,
                temperature=1,  # Set to default value for gpt-5, will be removed in payload
                stop_sequences=stop_sequences,
                use_responses_api=True,
                output_version="v0",
            )
        else:
            return ChatOpenAI(
                model=model,
                temperature=temperature,
                stop_sequences=stop_sequences,
            )

    elif source == "AzureOpenAI":
        try:
            from langchain_openai import AzureChatOpenAI
        except ImportError as e:
            raise ImportError(
                "langchain-openai package is required for Azure OpenAI models. Install with: pip install 'loom[llm-openai]'"
            ) from e
        API_VERSION = "2024-12-01-preview"
        model = model.replace("azure-", "")
        # Canonical Azure env vars (T7.2), with a warned legacy fallback to the
        # generic OPENAI_* names for backwards compatibility.
        api_key = os.getenv("AZURE_OPENAI_API_KEY")
        if api_key is None:
            api_key = os.getenv("OPENAI_API_KEY")
            if api_key is not None:
                logger.warning(
                    "AZURE_OPENAI_API_KEY is not set; falling back to OPENAI_API_KEY "
                    "for Azure OpenAI credentials"
                )
        azure_endpoint = os.getenv("AZURE_OPENAI_ENDPOINT")
        if azure_endpoint is None:
            azure_endpoint = os.getenv("OPENAI_ENDPOINT")
            if azure_endpoint is not None:
                logger.warning(
                    "AZURE_OPENAI_ENDPOINT is not set; falling back to OPENAI_ENDPOINT "
                    "for the Azure OpenAI endpoint"
                )
        return AzureChatOpenAI(
            openai_api_key=api_key,
            azure_endpoint=azure_endpoint,
            azure_deployment=model,
            openai_api_version=API_VERSION,
            temperature=temperature,
        )

    elif source == "Anthropic":
        try:
            from langchain_anthropic import ChatAnthropic
        except ImportError as e:
            raise ImportError(
                "langchain-anthropic package is required for Anthropic models. Install with: pip install 'loom[llm-anthropic]'"
            ) from e

        return ChatAnthropic(
            model=model,
            temperature=temperature,
            max_tokens=8192,
            stop_sequences=stop_sequences,
        )

    elif source == "Gemini":
        # Gemini is served through the OpenAI-compatible endpoint, so the
        # langchain-openai extra provides the client implementation.
        try:
            from langchain_openai import ChatOpenAI
        except ImportError as e:
            raise ImportError(
                "langchain-openai package is required for Gemini models. Install with: pip install 'loom[llm-openai]'"
            ) from e
        return ChatOpenAI(
            model=model,
            temperature=temperature,
            api_key=os.getenv("GEMINI_API_KEY"),
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            stop_sequences=stop_sequences,
        )

    elif source == "Groq":
        try:
            from langchain_openai import ChatOpenAI
        except ImportError as e:
            raise ImportError(
                "langchain-openai package is required for Groq models. Install with: pip install 'loom[llm-openai]'"
            ) from e
        return ChatOpenAI(
            model=model,
            temperature=temperature,
            api_key=os.getenv("GROQ_API_KEY"),
            base_url="https://api.groq.com/openai/v1",
            stop_sequences=stop_sequences,
        )

    elif source == "Ollama":
        try:
            from langchain_ollama import ChatOllama
        except ImportError as e:
            raise ImportError(
                "langchain-ollama package is required for Ollama models. Install with: pip install 'loom[llm-ollama]'"
            ) from e
        return ChatOllama(
            model=model,
            temperature=temperature,
        )

    elif source == "Bedrock":
        try:
            from langchain_aws import ChatBedrock
        except ImportError as e:
            raise ImportError(
                "langchain-aws package is required for Bedrock models. Install with: pip install 'loom[llm-bedrock]'"
            ) from e
        return ChatBedrock(
            model=model,
            temperature=temperature,
            stop_sequences=stop_sequences,
            region_name=os.getenv("AWS_REGION", "us-east-1"),
        )

    elif source == "Custom":
        # Custom LLM serving such as SGLang. Must expose an openai compatible API.
        if base_url is None:
            raise ValueError("base_url must be provided for customly served LLMs (source='Custom')")
        try:
            from langchain_openai import ChatOpenAI
        except ImportError as e:
            raise ImportError(
                "langchain-openai package is required for custom models. Install with: pip install 'loom[llm-openai]'"
            ) from e
        return ChatOpenAI(
            model=model,
            temperature=temperature,
            max_tokens=8192,
            stop_sequences=stop_sequences,
            base_url=base_url,
            api_key=api_key,
        )

    else:
        raise ValueError(
            f"Invalid source: {source}. Valid options are 'OpenAI', 'AzureOpenAI', 'Anthropic', 'Gemini', 'Groq', 'Bedrock', 'Ollama', or 'Custom'"
        )
