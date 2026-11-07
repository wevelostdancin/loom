import { useEffect, useState } from "react";

import type { Schedule, ScheduleKind } from "../api/types";
import { actions, useAppState } from "../store/appStore";
import "./SchedulesSection.css";

function scheduleLabel(item: Schedule): string {
  return item.kind === "every" ? `каждые ${item.every_minutes ?? "?"} мин` : "разово";
}

function whenText(iso: string | null | undefined): string {
  if (!iso) return "—";
  const time = Date.parse(iso);
  if (Number.isNaN(time)) return iso;
  return new Date(time).toLocaleString("ru-RU", {
    day: "2-digit",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}

/** Schedules (Task 6): list, create at/every, delete with inline confirmation. */
export function SchedulesSection() {
  const { schedules } = useAppState();
  const [kind, setKind] = useState<ScheduleKind>("every");
  const [at, setAt] = useState("");
  const [minutes, setMinutes] = useState("30");
  const [taskText, setTaskText] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null);

  useEffect(() => {
    void actions.refreshSchedules();
  }, []);

  const create = async () => {
    const text = taskText.trim();
    if (!text) {
      setError("Укажите текст задачи");
      return;
    }
    if (kind === "at" && !at) {
      setError("Укажите дату и время запуска");
      return;
    }
    if (kind === "every" && !(Number(minutes) >= 1)) {
      setError("Интервал — не меньше одной минуты");
      return;
    }
    const input =
      kind === "at"
        ? { kind, task_text: text, at: new Date(at).toISOString() }
        : { kind, task_text: text, every_minutes: Number(minutes) };
    const message = await actions.createSchedule(input);
    setError(message);
    if (!message) {
      setTaskText("");
      setAt("");
      setConfirmDelete(null);
    }
  };

  return (
    <section className="settings-section">
      <div className="settings-label">Расписания</div>
      <p className="settings-help">
        Плановые запуски: однократно к дате или каждые N минут. Наступившее расписание создаёт
        сессию и пишет в «Ждут меня».
      </p>
      {schedules.length > 0 ? (
        <ul className="schedule-list">
          {schedules.map((item) => (
            <li key={item.id}>
              <span className="chip">{scheduleLabel(item)}</span>
              <span className="schedule-when mono">{whenText(item.next_run_at)}</span>
              <span className="schedule-task">{item.task_text}</span>
              <button
                type="button"
                className="btn btn-ghost btn-sm"
                onClick={async () => {
                  // Two-press delete (the retention pattern): arm, then confirm.
                  if (confirmDelete !== item.id) {
                    setConfirmDelete(item.id);
                    return;
                  }
                  setConfirmDelete(null);
                  setError(await actions.deleteSchedule(item.id));
                }}
              >
                {confirmDelete === item.id ? "Подтвердите удаление" : "Удалить"}
              </button>
            </li>
          ))}
        </ul>
      ) : (
        <div className="settings-text">Расписаний нет</div>
      )}
      <form
        onSubmit={(event) => {
          event.preventDefault();
          void create();
        }}
      >
        <div className="settings-row">
          <div className="segmented" role="group" aria-label="Тип расписания">
            <button
              type="button"
              data-active={kind === "every"}
              aria-pressed={kind === "every"}
              onClick={() => setKind("every")}
            >
              Каждые N минут
            </button>
            <button
              type="button"
              data-active={kind === "at"}
              aria-pressed={kind === "at"}
              onClick={() => setKind("at")}
            >
              К дате
            </button>
          </div>
        </div>
        {kind === "at" ? (
          <div className="field">
            <label htmlFor="schedule-at">Дата и время</label>
            <input
              id="schedule-at"
              type="datetime-local"
              value={at}
              onChange={(event) => setAt(event.target.value)}
            />
          </div>
        ) : (
          <div className="field">
            <label htmlFor="schedule-minutes">Интервал, мин</label>
            <input
              id="schedule-minutes"
              type="number"
              min={1}
              value={minutes}
              onChange={(event) => setMinutes(event.target.value)}
            />
          </div>
        )}
        <div className="field">
          <label htmlFor="schedule-task">Задача</label>
          <input
            id="schedule-task"
            value={taskText}
            placeholder="Что должен сделать агент"
            onChange={(event) => setTaskText(event.target.value)}
          />
        </div>
        <div className="settings-row">
          <button type="submit" className="btn btn-sm">
            Создать
          </button>
        </div>
        {error ? (
          <p className="form-error" role="alert">
            {error}
          </p>
        ) : null}
      </form>
    </section>
  );
}
