"""Hermetic environment for the eval probes.

Same contract as tests/conftest.py: ambient LOOM_* configuration and provider
credentials must not leak into the probes — every one of them constructs its
own LoomConfig and asserts deterministic artifacts.
"""

from __future__ import annotations

import os

import pytest

#: Provider names the LLM factory / readiness probe read (tests/conftest.py
#: isolates the same names for the same reason).
_PROVIDER_KEYS = (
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
    for name in [name for name in os.environ if name.startswith("LOOM_")]:
        monkeypatch.delenv(name)
    for name in _PROVIDER_KEYS:
        monkeypatch.delenv(name, raising=False)
