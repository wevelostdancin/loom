"""Session budget: money, steps, tool calls and wall time (§9)."""

from __future__ import annotations

import time
from dataclasses import dataclass, field

__all__ = ["Budget", "BudgetExceeded"]


class BudgetExceeded(RuntimeError):
    """The loop may not start another model call."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class Budget:
    """Limits for one session; ``check`` runs before every model call."""

    max_usd: float = 2.0
    max_steps: int = 40
    max_tool_calls: int = 200
    max_wall_minutes: float = 120.0
    spent_usd: float = 0.0
    steps: int = 0
    tool_calls: int = 0
    started_at: float = field(default_factory=time.monotonic)
    #: Wall-clock deadline in epoch seconds, persisted with the loop state: a
    #: restart continues the original budget instead of granting a fresh one.
    #: None keeps the in-process limit from started_at.
    absolute_deadline_epoch: float | None = None

    def check(self, *, now: float | None = None) -> None:
        """Refuse the next model call when any limit is spent.

        now is epoch seconds when the session has an absolute deadline (the
        durable clock) and monotonic seconds otherwise (the in-process one).
        """
        if self.steps >= self.max_steps:
            raise BudgetExceeded(f"step budget exhausted ({self.steps}/{self.max_steps})")
        if self.spent_usd >= self.max_usd:
            raise BudgetExceeded(
                f"cost budget exhausted (${self.spent_usd:.2f}/${self.max_usd:.2f})"
            )
        if self.tool_calls >= self.max_tool_calls:
            raise BudgetExceeded(
                f"tool-call budget exhausted ({self.tool_calls}/{self.max_tool_calls})"
            )
        if self.absolute_deadline_epoch is not None:
            current_epoch = time.time() if now is None else now
            over = current_epoch - self.absolute_deadline_epoch
            if over >= 0:
                raise BudgetExceeded(
                    f"wall-clock budget exhausted (the session deadline passed {over / 60:.0f} min ago)"
                )
            return
        current = time.monotonic() if now is None else now
        elapsed = (current - self.started_at) / 60
        if elapsed >= self.max_wall_minutes:
            raise BudgetExceeded(f"wall-clock budget exhausted ({elapsed:.0f} min)")

    def charge_step(self, usd: float = 0.0) -> None:
        self.steps += 1
        self.spent_usd += usd

    def charge_tool_call(self) -> None:
        self.tool_calls += 1
