import { useState } from "react";

import { actions, useAppState } from "../store/appStore";
import { Icon } from "./Icons";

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
  const goal = app.goal && app.goal.phase === "active" ? app.goal : null;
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
          </div>
        ) : null}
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
      {error ? (
        <p className="form-error goal-error" role="alert">
          {error}
        </p>
      ) : null}
    </form>
  );
}
