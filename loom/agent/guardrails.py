"""Failure-classifying guardrails: warn before a loop is halted (Hermes pattern).

The loop's binary "same action N times -> stop" becomes a ladder. Every class
of stall has two thresholds: at ``warn_at`` the model is steered once with an
observation ("change the approach") and the run continues; at ``halt_at`` the
run stops with the same reason shape the loop already used. Counters reset on
a step that produced a new artifact, so a genuine piece of progress re-arms the
ladder instead of leaving the run one repeat away from a false halt.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum

__all__ = [
    "DEFAULT_GUARDRAILS",
    "FREE_GUARDRAILS",
    "GuardrailAction",
    "GuardrailConfig",
    "GuardrailKind",
    "GuardrailThresholds",
    "GuardrailVerdict",
    "Guardrails",
]


class GuardrailKind(StrEnum):
    """What kind of stall a verdict describes."""

    REPEATED_ACTION = "repeated_action"
    REPEATED_RESULT = "repeated_result"
    NO_PROGRESS = "no_progress"


class GuardrailAction(StrEnum):
    """What the loop should do with a verdict."""

    WARN = "warn"
    HALT = "halt"


@dataclass(frozen=True)
class GuardrailThresholds:
    """When one class warns and when it halts (counts are inclusive)."""

    warn_at: int
    halt_at: int

    def __post_init__(self) -> None:
        if self.warn_at < 1:
            raise ValueError("warn_at must be at least 1")
        if self.halt_at <= self.warn_at:
            raise ValueError("halt_at must be greater than warn_at")

    def action_for(self, count: int) -> GuardrailAction | None:
        """The action for a count, or None while the run is below both."""
        if count >= self.halt_at:
            return GuardrailAction.HALT
        if count >= self.warn_at:
            return GuardrailAction.WARN
        return None


def _thresholds(warn_at: int, halt_at: int) -> GuardrailThresholds:
    return GuardrailThresholds(warn_at=warn_at, halt_at=halt_at)


@dataclass(frozen=True)
class GuardrailConfig:
    """The ladder of one run: one pair of thresholds per failure class."""

    repeated_action: GuardrailThresholds = field(default_factory=lambda: _thresholds(2, 4))
    repeated_result: GuardrailThresholds = field(default_factory=lambda: _thresholds(2, 3))
    no_progress: GuardrailThresholds = field(default_factory=lambda: _thresholds(2, 3))

    def thresholds_for(self, kind: GuardrailKind) -> GuardrailThresholds:
        if kind is GuardrailKind.REPEATED_ACTION:
            return self.repeated_action
        if kind is GuardrailKind.REPEATED_RESULT:
            return self.repeated_result
        return self.no_progress


DEFAULT_GUARDRAILS = GuardrailConfig()

#: The Explore (free) ladder (spec §5.2): loop protection stays, but a research
#: drive legitimately repeats actions and results while it converges -- a
#: parameter sweep, a script debugged three times, a job polled while it runs.
#: All three pairs are widened, not only repeated-action: the 2/3 defaults
#: killed an investigation that was still making progress on a third similar
#: read. The loop's legacy ``max_repeats`` stop stays a floor under the ladder.
FREE_GUARDRAILS = replace(
    DEFAULT_GUARDRAILS,
    repeated_action=_thresholds(6, 12),
    repeated_result=_thresholds(4, 8),
    no_progress=_thresholds(4, 8),
)


@dataclass(frozen=True)
class GuardrailVerdict:
    """One warning or halt, with the steering/halt text already written."""

    kind: GuardrailKind
    action: GuardrailAction
    count: int
    reason: str


def _reason(kind: GuardrailKind, action: GuardrailAction, count: int) -> str:
    """The steering text of a warning, or the legacy-shaped halt reason."""
    if action is GuardrailAction.HALT:
        if kind is GuardrailKind.REPEATED_ACTION:
            return f"the same action was repeated {count} times"
        if kind is GuardrailKind.REPEATED_RESULT:
            return f"the same result was repeated {count} times"
        return f"{count} steps in a row produced no new artifacts"
    if kind is GuardrailKind.REPEATED_ACTION:
        return f"the last {count} steps repeated the same action; change the approach"
    if kind is GuardrailKind.REPEATED_RESULT:
        return f"the last {count} steps repeated the same result; change the approach"
    return f"the last {count} steps produced no new artifact; change the approach"


@dataclass
class Guardrails:
    """The counters and thresholds of one run.

    A warning is issued at most once per class per run; a counter reset (a new
    artifact) only re-arms the counts, not the warning. The loop owns the idle
    count and passes it in, because the same counter also drives its own
    recovery nudge.
    """

    config: GuardrailConfig = field(default_factory=lambda: DEFAULT_GUARDRAILS)
    _warned: set[GuardrailKind] = field(default_factory=set, init=False)
    _actions: dict[str, int] = field(default_factory=dict, init=False)
    _results: int = field(default=0, init=False)
    _last_result: str | None = field(default=None, init=False)

    @classmethod
    def for_run(
        cls,
        *,
        max_repeats: int = 2,
        no_progress_window: int = 3,
        config: GuardrailConfig | None = None,
    ) -> Guardrails:
        """Build a run's ladder without halting before the legacy thresholds.

        The old repeated-action stop fires after ``max_repeats + 1`` occurrences
        and the old no-progress stop after ``no_progress_window + 1`` idle
        steps. The ladder keeps its halt at or above both, so the legacy stop
        stays the earliest one and existing sessions behave as before.
        """
        base = config or DEFAULT_GUARDRAILS
        return cls(
            config=replace(
                base,
                repeated_action=replace(
                    base.repeated_action,
                    halt_at=max(base.repeated_action.halt_at, max_repeats + 1),
                ),
                no_progress=replace(
                    base.no_progress,
                    halt_at=max(base.no_progress.halt_at, no_progress_window + 1),
                ),
            )
        )

    def observe_action(self, action_hash: str) -> GuardrailVerdict | None:
        """Count one declared action (same tool and arguments)."""
        count = self._actions.get(action_hash, 0) + 1
        self._actions[action_hash] = count
        return self._verdict(GuardrailKind.REPEATED_ACTION, count)

    def observe_result(self, observation: str) -> GuardrailVerdict | None:
        """Count one observation, consecutive and non-empty."""
        if not observation:
            return None
        if observation == self._last_result:
            self._results += 1
        else:
            self._results = 1
            self._last_result = observation
        return self._verdict(GuardrailKind.REPEATED_RESULT, self._results)

    def observe_idle(self, idle: int) -> GuardrailVerdict | None:
        """Count idle steps without a new artifact (owned by the loop)."""
        return self._verdict(GuardrailKind.NO_PROGRESS, idle)

    def reset(self, keep_action: str | None = None) -> None:
        """Re-arm the counters after a step produced a new artifact.

        The action of the artifact step itself keeps its count: it was the
        progress, not the stall, and dropping it would hide the first repeat
        after the artifact.
        """
        kept = self._actions.get(keep_action) if keep_action is not None else None
        self._actions.clear()
        if kept is not None and keep_action is not None:
            self._actions[keep_action] = kept
        self._results = 0
        self._last_result = None

    def _verdict(self, kind: GuardrailKind, count: int) -> GuardrailVerdict | None:
        action = self.config.thresholds_for(kind).action_for(count)
        if action is None:
            return None
        if action is GuardrailAction.WARN:
            if kind in self._warned:
                return None
            self._warned.add(kind)
        return GuardrailVerdict(
            kind=kind,
            action=action,
            count=count,
            reason=_reason(kind, action, count),
        )
