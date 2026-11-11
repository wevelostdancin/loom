import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import type { Goal } from "../api/types";

import { barGoal, goalAction, GoalError, type GoalBarActions } from "./GoalBar";

function goal(phase: Goal["phase"]): Goal {
  return {
    id: "g1",
    objective: "довести корпус",
    phase,
    rounds: 2,
    max_rounds: 5,
  };
}

/** The store actions the bar drives, stubbed: no network in a bar test. */
function fake(overrides: Partial<GoalBarActions> = {}): GoalBarActions {
  return {
    pauseGoal: vi.fn(async () => null),
    resumeGoal: vi.fn(async () => null),
    resumeSession: vi.fn(async () => true),
    continueSession: vi.fn(async () => null),
    closeGoal: vi.fn(async () => null),
    ...overrides,
  };
}

describe("barGoal", () => {
  it("keeps the bar for a goal that is still going", () => {
    expect(barGoal(goal("active"))).not.toBeNull();
    expect(barGoal(goal("paused"))).not.toBeNull();
  });

  it("drops the bar once the goal is closed or blocked", () => {
    expect(barGoal(goal("complete"))).toBeNull();
    expect(barGoal(goal("blocked"))).toBeNull();
    expect(barGoal(null)).toBeNull();
  });
});

describe("goalAction", () => {
  it("active: «Пауза» calls pauseGoal", async () => {
    const bar = fake();
    const action = goalAction(goal("active"), "running", bar);

    expect(action.label).toBe("Пауза");
    expect(await action.run("S1")).toBeNull();
    expect(bar.pauseGoal).toHaveBeenCalledTimes(1);
    expect(bar.resumeGoal).not.toHaveBeenCalled();
    expect(bar.continueSession).not.toHaveBeenCalled();
  });

  it("paused: «Продолжить» resumes first, then sends the continue message", async () => {
    const order: string[] = [];
    const bar = fake({
      resumeGoal: vi.fn(async () => {
        order.push("resume");
        return null;
      }),
      continueSession: vi.fn(async (sessionId: string, taskText: string) => {
        order.push(`${sessionId}:${taskText}`);
        return null;
      }),
    });
    const action = goalAction(goal("paused"), "done", bar);

    expect(action.label).toBe("Продолжить");
    expect(await action.run("S1")).toBeNull();
    expect(order).toEqual(["resume", "S1:Продолжь цель: довести корпус"]);
  });

  it("paused drive: «Продолжить» wakes the parked drive instead of queueing a message", async () => {
    const order: string[] = [];
    const bar = fake({
      resumeGoal: vi.fn(async () => {
        order.push("goal");
        return null;
      }),
      resumeSession: vi.fn(async () => {
        order.push("drive");
        return true;
      }),
    });
    const action = goalAction(goal("paused"), "paused", bar);

    expect(await action.run("S1")).toBeNull();
    expect(order).toEqual(["goal", "drive"]);
    expect(bar.continueSession).not.toHaveBeenCalled();
  });

  it("paused drive: a failed wake is the inline error", async () => {
    const bar = fake({ resumeSession: vi.fn(async () => false) });
    expect(await goalAction(goal("paused"), "paused", bar).run("S1")).toBe(
      "Не удалось продолжить запуск",
    );
  });

  it("paused: a failed resume is the inline error and the message is not sent", async () => {
    const bar = fake({ resumeGoal: vi.fn(async () => "сеть недоступна") });
    const action = goalAction(goal("paused"), "done", bar);

    expect(await action.run("S1")).toBe("сеть недоступна");
    expect(bar.continueSession).not.toHaveBeenCalled();
  });

  it("paused: a failed continue message is returned, not swallowed", async () => {
    const bar = fake({ continueSession: vi.fn(async () => "сессия истекла") });
    expect(await goalAction(goal("paused"), "done", bar).run("S1")).toBe("сессия истекла");
  });
});

describe("GoalError", () => {
  it("renders the failure inline as an alert", () => {
    const html = renderToStaticMarkup(createElement(GoalError, { error: "сеть недоступна" }));
    expect(html).toContain('role="alert"');
    expect(html).toContain("сеть недоступна");
  });

  it("renders nothing without a failure", () => {
    expect(renderToStaticMarkup(createElement(GoalError, { error: null }))).toBe("");
  });
});
