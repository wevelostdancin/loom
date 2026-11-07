import { useState } from "react";

import { actions, useAppState } from "../store/appStore";

/**
 * Goal context bar above the composer (the DSH goal pattern): the active goal
 * with its round counter and the two goal actions. The control does not exist
 * until there is something to show — a goal to steer, or a finished drive that
 * can be given one.
 */
export function GoalBar() {
  const app = useAppState();
  const goal = app.goal && app.goal.phase === "active" ? app.goal : null;
  const status = app.current?.session.status;
  const finished = ["done", "failed", "refused", "cancelled"].includes(status ?? "");
  const [drafting, setDrafting] = useState(false);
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
    return (
      <div className="context-card goal-bar">
        <span className="goal-objective" title={goal.objective}>
          {goal.objective}
        </span>
        <span className="goal-rounds">
          раунды {goal.rounds}/{goal.max_rounds}
        </span>
        <button
          type="button"
          className="btn btn-ghost btn-sm"
          onClick={async () =>
            setError(
              await actions.continueSession(
                app.currentId ?? "",
                `Продолжь цель: ${goal.objective}`,
              ),
            )
          }
        >
          Продолжить
        </button>
        <button
          type="button"
          className="btn btn-ghost btn-sm"
          onClick={async () => setError(await actions.closeGoal())}
        >
          Закрыть цель
        </button>
        {error ? (
          <p className="form-error goal-error" role="alert">
            {error}
          </p>
        ) : null}
      </div>
    );
  }

  if (!finished || !app.currentId) return null;

  if (!drafting) {
    return (
      <div className="context-card goal-bar">
        <button type="button" className="btn btn-ghost btn-sm" onClick={() => setDrafting(true)}>
          Поставить цель
        </button>
      </div>
    );
  }

  return (
    <form
      className="context-card goal-bar"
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
      {error ? (
        <p className="form-error goal-error" role="alert">
          {error}
        </p>
      ) : null}
    </form>
  );
}
