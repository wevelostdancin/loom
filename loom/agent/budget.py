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
    """Limits for one session; ``check`` runs before every model call.

    A limit of 0 is unlimited: the check never stops on it. Money, steps and
    tool calls are still counted (the cost stays a report, not a gate).
    """

    max_usd: float = 0.0
    max_steps: int = 0
    max_tool_calls: int = 0
    max_wall_minutes: float = 0.0
    spent_usd: float = 0.0
    #: Cost held for the in-flight model call (reservation-before-call). A
    #: second call cannot spend money the first one may still consume.
    reserved_usd: float = 0.0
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
        if self.max_steps > 0 and self.steps >= self.max_steps:
            raise BudgetExceeded(f"step budget exhausted ({self.steps}/{self.max_steps})")
        if self.max_usd > 0 and self.spent_usd >= self.max_usd:
            raise BudgetExceeded(
                f"cost budget exhausted (${self.spent_usd:.2f}/${self.max_usd:.2f})"
            )
        if self.max_tool_calls > 0 and self.tool_calls >= self.max_tool_calls:
            raise BudgetExceeded(
                f"tool-call budget exhausted ({self.tool_calls}/{self.max_tool_calls})"
            )
        if self.absolute_deadline_epoch is not None:
            # The durable clock: a stored deadline is always in force, even
            # when the current config runs unlimited wall time — a restart
            # continues the original budget instead of granting a fresh one.
            current_epoch = time.time() if now is None else now
            over = current_epoch - self.absolute_deadline_epoch
            if over >= 0:
                raise BudgetExceeded(
                    f"wall-clock budget exhausted (the session deadline passed {over / 60:.0f} min ago)"
                )
            return
        if self.max_wall_minutes <= 0:
            # Unlimited wall time and no stored deadline: no wall clock stops
            # this session.
            return
        current = time.monotonic() if now is None else now
        elapsed = (current - self.started_at) / 60
        if elapsed >= self.max_wall_minutes:
            raise BudgetExceeded(f"wall-clock budget exhausted ({elapsed:.0f} min)")

    def reserve(self, usd: float) -> float:
        """Hold the estimated cost of the next call; return the reservation.

        Raises:
            BudgetExceeded: The reservation would exceed the USD cap.
        """
        if usd <= 0:
            return 0.0
        if self.max_usd <= 0:
            # Unlimited: the hold is still tracked, but nothing is refused.
            self.reserved_usd += usd
            return usd
        if self.spent_usd + self.reserved_usd + usd > self.max_usd:
            raise BudgetExceeded(
                f"cost budget exhausted (spent {self.spent_usd:.2f},"
                f" reserved {self.reserved_usd:.2f}, needed {usd:.2f},"
                f" cap {self.max_usd:.2f})"
            )
        self.reserved_usd += usd
        return usd

    def settle(self, reserved: float, actual: float) -> None:
        """Release a reservation and charge the actual cost of the call."""
        self.reserved_usd = max(0.0, self.reserved_usd - max(0.0, reserved))
        self.spent_usd += max(0.0, actual)

    def charge_step(self, usd: float = 0.0) -> None:
        self.steps += 1
        self.spent_usd += usd

    def charge_tool_call(self) -> None:
        self.tool_calls += 1
