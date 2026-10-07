"""Prompts for the Loom agent (tech-spec §2.3)."""

from loom.core.prompts.system import SYSTEM_PROMPT
from loom.core.prompts.templates import INTERPRET_TEMPLATE, PARAMS_TEMPLATE, PLAN_TEMPLATE

__all__ = [
    "INTERPRET_TEMPLATE",
    "PARAMS_TEMPLATE",
    "PLAN_TEMPLATE",
    "SYSTEM_PROMPT",
]
