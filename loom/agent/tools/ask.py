"""Ask the operator: a durable question tool, not a dead-end message.

The model may need one or two decisions before it can act (which sample is the
control, which reference, whether to spend compute). The tool raises
QuestionRequired; the drive persists the questions as a HITL gate and resumes
when the operator answers, appending exactly one tool answer to the transcript.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import Field

from loom.agent.tools.base import ToolArgs, ToolEffect, ToolRegistry, ToolResult, ToolSpec

__all__ = ["AskUserArgs", "AskUserTool", "Question", "QuestionRequired"]

MAX_QUESTIONS = 4
MAX_OPTIONS = 6


class Question(ToolArgs):
    question: str
    options: list[str] = Field(default_factory=list)
    multi_select: bool = False


class AskUserArgs(ToolArgs):
    questions: list[Question] = Field(default_factory=list)


class QuestionRequired(RuntimeError):
    """Raised by the ask_user handler; the loop attaches the tool call id."""

    def __init__(
        self,
        questions: tuple[dict[str, Any], ...],
        *,
        call_id: str | None = None,
    ) -> None:
        super().__init__("the agent asked the operator a question")
        self.questions = questions
        self.call_id = call_id


class AskUserTool:
    """One tool, no state: the questions travel in the exception."""

    def register(self, registry: ToolRegistry) -> None:
        registry.register(
            ToolSpec(
                name="ask_user",
                description=(
                    "Ask the operator 1-4 questions when a decision or missing fact blocks you. "
                    "Each question: text plus optional options (recommended first); omit options "
                    "for free text. Prefer inspecting the data over asking."
                ),
                effect=ToolEffect.READ,
                args_model=AskUserArgs,
                run=self.ask,
            )
        )

    def ask(self, args: Mapping[str, Any]) -> ToolResult:
        raw = args.get("questions")
        if not isinstance(raw, list) or not raw:
            return ToolResult(ok=False, error="questions must be a non-empty array")
        if len(raw) > MAX_QUESTIONS:
            return ToolResult(ok=False, error=f"at most {MAX_QUESTIONS} questions per call")
        questions: list[dict[str, Any]] = []
        for index, item in enumerate(raw):
            if not isinstance(item, Mapping):
                return ToolResult(ok=False, error=f"questions[{index}] must be an object")
            text = str(item.get("question") or "").strip()
            if not text:
                return ToolResult(ok=False, error=f"questions[{index}].question is required")
            options = item.get("options") or []
            if not isinstance(options, list) or not all(isinstance(opt, str) for opt in options):
                return ToolResult(ok=False, error=f"questions[{index}].options must be strings")
            cleaned = [opt.strip() for opt in options if opt.strip()][:MAX_OPTIONS]
            questions.append(
                {
                    "question": text,
                    "options": cleaned,
                    "multi_select": bool(item.get("multi_select")) and bool(cleaned),
                }
            )
        raise QuestionRequired(tuple(questions))
