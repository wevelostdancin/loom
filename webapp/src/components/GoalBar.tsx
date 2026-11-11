import { useState } from "react";

import type { Goal, SessionStatus } from "../api/types";
import { actions, useAppState } from "../store/appStore";
import { Icon } from "./Icons";

/** A goal the bar keeps on screen: still going, whether driving or paused. */
export function barGoal(goal: Goal | null): Goal | null {
  return goal && (goal.phase === "active" || goal.phase === "paused") ? goal : null;
}

/** The goal actions the bar drives; the store is the default. */
export type GoalBarActions = Pick<
  typeof actions,
  "pauseGoal" | "resumeGoal" | "resumeSession" | "continueSession" | "closeGoal"
>;

/**
 * The bar's one goal button: pause an active goal, or resume a paused one.
 *
 * A drive paused at its boundary resumes from the kept LoopState; a finished
 * session has no drive to resume, so the next round starts with the continue
 * message. The first failure is the inline error, so a failed resume never
 * sends the message.
 */
export function goalAction(
  goal: Goal,
  status: SessionStatus | null | undefined,
  bar: GoalBarActions = actions,
): { label: string; run: (sessionId: string) => Promise<string | null> } {
  if (goal.phase === "paused") {
    return {
      label: "Продолжить",
      run: async (sessionId) => {
        const failure = await bar.resumeGoal();
        if (failure) return failure;
        if (status === "paused") {
          // The drive is still parked: wake it instead of queueing a message
          // it would never read.
          return (await bar.resumeSession()) ? null : "Не удалось продолжить запуск";
        }
        return bar.continueSession(sessionId, `Продолжь цель: ${goal.objective}`);
      },
    };
  }
  return { label: "Пауза", run: () => bar.pauseGoal() };
}

/** The bar's failure line: inline at the point of action (ui-brief §5). */
export function GoalError({ error }: { error: string | null }) {
  return error ? (
    <p className="form-error goal-error" role="alert">
      {error}
    </p>
  ) : null;
}

/**
 * Goal context above the composer (the DSH goal pattern): the active goal with
 * its round counter and the two goal actions.
 *
 * The bar is one collapsed line by default — the objective, the round and a
 * chevron. A card that only grows and never folds sits on top of the
 * conversation and cannot be dismissed; folding it keeps the goal visible
 * without owning the composer.
 */
export function GoalBar() {
  const app = useAppState();
  const goal = barGoal(app.goal);
  const status = app.current?.session.status;
  const finished = ["done", "failed", "refused", "cancelled"].includes(status ?? "");
  const [drafting, setDrafting] = useState(false);
  const [open, setOpen] = useState(false);
  const [objective, setObjective] = useState("");
  const [error, setError] = useState<string | null>(null);

  const submit = async () => {
    const text = objective.trim();
    if (!text) return;
    const message = await actions.setGoal(text);
    setError(message);
    if (!message) {
      setObjective("");
      setDrafting(false);
    }
  };

  if (goal) {
    const action = goalAction(goal, status);
    return (
      <div className="context-card goal-bar" data-collapsed={!open}>
        <button
          type="button"
          className="context-head goal-head"
          aria-expanded={open}
          onClick={() => setOpen((value) => !value)}
          title={open ? "Свернуть цель" : "Развернуть цель"}
        >
          <span className="context-title">Цель</span>
          <span className="goal-objective" title={goal.objective}>
            {goal.objective}
          </span>
          <span className="context-meta">
            раунд {goal.rounds}/{goal.max_rounds}
          </span>
          <span className="context-chevron" aria-hidden="true">
            <Icon name="chevron" size={13} />
          </span>
        </button>
        {open ? (
          <div className="goal-actions">
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              onClick={async () => setError(await action.run(app.currentId ?? ""))}
            >
              {action.label}
            </button>
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              onClick={async () => setError(await actions.closeGoal())}
            >
              Закрыть цель
            </button>
          </div>
        ) : null}
        <GoalError error={error} />
      </div>
    );
  }

  if (!finished || !app.currentId) return null;

  if (!drafting) {
    return (
      <button type="button" className="goal-add" onClick={() => setDrafting(true)}>
        <Icon name="plus" size={13} /> Поставить цель
      </button>
    );
  }

  return (
    <form
      className="context-card goal-bar goal-draft"
      onSubmit={(event) => {
        event.preventDefault();
        void submit();
      }}
    >
      <input
        className="goal-input"
        value={objective}
        autoFocus
        placeholder="Цель сессии — что агент должен довести до конца…"
        aria-label="Цель сессии"
        onChange={(event) => setObjective(event.target.value)}
      />
      <div className="goal-actions">
        <button
          type="submit"
          className="btn btn-primary btn-sm"
          disabled={objective.trim().length === 0}
        >
          Поставить
        </button>
        <button type="button" className="btn btn-ghost btn-sm" onClick={() => setDrafting(false)}>
          Отмена
        </button>
      </div>
      <GoalError error={error} />
    </form>
  );
}
