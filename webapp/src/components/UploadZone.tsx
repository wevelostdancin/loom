import { useCallback, useEffect, useId, useMemo, useReducer, useRef, useState } from "react";

import { api, uploadFile } from "../api/client";
import type { UploadKind, UploadResult } from "../api/types";
import { formatBytes } from "../lib/format";
import { Button } from "../ui/Button";
import { UPLOAD_KIND_LABEL } from "./FileViewer";
import { Icon } from "./Icons";

import "./UploadZone.css";

/**
 * Fired after a successful upload: the inspector's "Файлы" tab listens for it
 * and refreshes its list. The composer and the inspector are siblings without
 * a shared store slice, and a browser event keeps them decoupled.
 */
export const UPLOADS_CHANGED_EVENT = "loom:uploads-changed";

/**
 * Soft limit of the browser side. The server owns the real cap
 * (`LOOM_UPLOAD_MAX_MB`, 2 GB by default): we warn and still send the file,
 * because only the server knows its configured limit.
 */
export const SOFT_LIMIT_BYTES = 2 * 1024 ** 3;

function notifyUploadsChanged(): void {
  window.dispatchEvent(new Event(UPLOADS_CHANGED_EVENT));
}

/** Files above the soft limit still upload: the server owns the real cap. */
export function isOversized(size: number): boolean {
  return size > SOFT_LIMIT_BYTES;
}

export type UploadPhase = "uploading" | "done" | "error" | "cancelled";

/** One file as the progress list shows it. */
export interface UploadTask {
  id: number;
  name: string;
  size: number;
  phase: UploadPhase;
  loaded: number;
  total: number;
  /** The server's detail on failure. */
  detail?: string;
  /** Detected kind, known only after the server answered. */
  kind?: UploadKind;
}

export type UploadAction =
  | { type: "start"; id: number; name: string; size: number }
  | { type: "progress"; id: number; loaded: number; total: number }
  | { type: "done"; id: number; result: UploadResult }
  | { type: "error"; id: number; detail: string }
  | { type: "cancelled"; id: number }
  | { type: "dismiss"; ids: number[] }
  | { type: "clear" };

/** Percentage a screen reader reads: whole numbers, clamped to 0..100. */
export function uploadPercent(loaded: number, total: number): number {
  if (!Number.isFinite(total) || total <= 0) return 0;
  return Math.max(0, Math.min(100, Math.round((loaded / total) * 100)));
}

/** The whole upload lifecycle of one file, as a pure reducer. */
export function uploadReducer(state: UploadTask[], action: UploadAction): UploadTask[] {
  if (action.type === "clear") return [];
  if (action.type === "dismiss") return state.filter((task) => !action.ids.includes(task.id));
  if (action.type === "start") {
    return [
      ...state,
      {
        id: action.id,
        name: action.name,
        size: action.size,
        phase: "uploading",
        loaded: 0,
        total: action.size,
      },
    ];
  }
  const update = (change: (task: UploadTask) => UploadTask): UploadTask[] =>
    state.map((task) => (task.id === action.id ? change(task) : task));
  switch (action.type) {
    case "progress":
      return update((task) => ({ ...task, loaded: action.loaded, total: action.total }));
    case "done":
      return update((task) => ({
        ...task,
        phase: "done",
        loaded: task.size,
        total: task.size,
        detail: undefined,
        kind: action.result.kind,
      }));
    case "error":
      return update((task) => ({ ...task, phase: "error", detail: action.detail }));
    case "cancelled":
      return update((task) => ({ ...task, phase: "cancelled" }));
  }
}

/**
 * The zone's own memory: the rows, plus "this session already received a file".
 *
 * A finished upload outlives its row. The composer offers "Сделать папкой
 * данных" while the zone knows a file arrived, not while a row happens to be
 * on screen — otherwise the affordance disappears with the auto-hidden notice.
 */
export interface UploadZoneState {
  tasks: UploadTask[];
  hasCompleted: boolean;
}

export const EMPTY_UPLOAD_ZONE: UploadZoneState = { tasks: [], hasCompleted: false };

export function uploadZoneReducer(state: UploadZoneState, action: UploadAction): UploadZoneState {
  const tasks = uploadReducer(state.tasks, action);
  if (action.type === "done") return { tasks, hasCompleted: true };
  // A session switch clears the list; the next session starts with a clean slate.
  if (action.type === "clear") return { tasks, hasCompleted: false };
  return { tasks, hasCompleted: state.hasCompleted };
}

/** Done and cancelled rows leave on their own after this long. */
export const AUTO_HIDE_MS = 6_000;
/** How often the list is swept for rows whose notice has expired. */
export const AUTO_HIDE_TICK_MS = 1_000;

export interface AutoHideOptions {
  tasks: () => UploadTask[];
  /** True while the keyboard focus is inside the list the rows live in. */
  focusInside: () => boolean;
  dismiss: (ids: number[]) => void;
  now?: () => number;
  delayMs?: number;
  tickMs?: number;
}

/**
 * Hide settled rows after a delay, as an interval the caller owns.
 *
 * Only done/cancelled rows are swept: an error is a fact the operator has to
 * read, so it stays until it is closed. The focus check is per tick, not per
 * row: while the keyboard is inside the list nothing disappears under the
 * cursor (the user may be reading or tabbing through the notices), and the
 * first tick after focus leaves hides what is already due.
 */
export function startAutoHide({
  tasks,
  focusInside,
  dismiss,
  now = Date.now,
  delayMs = AUTO_HIDE_MS,
  tickMs = AUTO_HIDE_TICK_MS,
}: AutoHideOptions): () => void {
  const settledAt = new Map<number, number>();
  const sweep = () => {
    const settled = tasks().filter((task) => task.phase === "done" || task.phase === "cancelled");
    const present = new Set(settled.map((task) => task.id));
    for (const id of settledAt.keys()) if (!present.has(id)) settledAt.delete(id);
    const at = now();
    for (const task of settled) if (!settledAt.has(task.id)) settledAt.set(task.id, at);
    const due = settled
      .filter((task) => at - (settledAt.get(task.id) ?? at) >= delayMs)
      .map((task) => task.id);
    if (due.length === 0) return;
    if (focusInside()) return;
    for (const id of due) settledAt.delete(id);
    dismiss(due);
  };
  // Prime the clock at mount, so "six seconds" means six seconds from now.
  sweep();
  const timer = setInterval(sweep, tickMs);
  return () => clearInterval(timer);
}

/**
 * Stream one file and report every step through `dispatch`.
 *
 * Returns the server's result on success and null on failure; a cancelled
 * upload is its own phase, never an error, because the user asked for it.
 */
export async function runUpload(
  sessionId: string,
  file: File,
  id: number,
  dispatch: (action: UploadAction) => void,
  controller: AbortController,
): Promise<UploadResult | null> {
  dispatch({ type: "start", id, name: file.name, size: file.size });
  try {
    const result = await uploadFile(sessionId, file, {
      onProgress: (loaded, total) => dispatch({ type: "progress", id, loaded, total }),
      signal: controller.signal,
    });
    dispatch({ type: "done", id, result });
    return result;
  } catch (reason) {
    if (controller.signal.aborted) {
      dispatch({ type: "cancelled", id });
      return null;
    }
    // ApiError carries the server's `detail`; anything else keeps its message.
    const detail = reason instanceof Error ? reason.message : "не удалось загрузить файл";
    dispatch({ type: "error", id, detail });
    return null;
  }
}

/** One file in the progress list: name, bar, percentage, cancel or close. */
export function UploadTaskRow({
  task,
  onCancel,
  onDismiss,
}: {
  task: UploadTask;
  onCancel: (id: number) => void;
  onDismiss: (id: number) => void;
}) {
  const percent = uploadPercent(task.loaded, task.total);
  return (
    <li className="upload-task" data-phase={task.phase}>
      <div className="upload-task-head">
        <span className="upload-task-name" title={task.name}>
          {task.name}
        </span>
        <span className="upload-task-size mono">{formatBytes(task.size)}</span>
        {task.phase === "uploading" ? (
          <button
            type="button"
            className="ui-icon-btn ui-icon-btn-sm"
            aria-label={`Отменить загрузку ${task.name}`}
            onClick={() => onCancel(task.id)}
          >
            <Icon name="close" size={12} />
          </button>
        ) : (
          // A settled notice is closed by hand too: auto-hide must never be the
          // only way out, and an error waits exactly as long as the reader needs.
          <button
            type="button"
            className="ui-icon-btn ui-icon-btn-sm upload-task-dismiss"
            aria-label={`Убрать уведомление: ${task.name}`}
            onClick={() => onDismiss(task.id)}
          >
            <Icon name="close" size={12} />
          </button>
        )}
      </div>
      {task.phase === "uploading" ? (
        <>
          <div
            className="upload-progress"
            role="progressbar"
            aria-label={`Загрузка ${task.name}`}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={percent}
            aria-valuetext={`${percent}%`}
          >
            <span style={{ width: `${percent}%` }} />
          </div>
          <span className="upload-task-meta mono">{percent}%</span>
        </>
      ) : null}
      {task.phase === "done" ? (
        <span className="upload-task-ok">
          <Icon name="check" size={12} />
          Загружено{task.kind ? ` · ${UPLOAD_KIND_LABEL[task.kind]}` : ""}
        </span>
      ) : null}
      {task.phase === "error" ? (
        <span className="upload-task-error" role="alert">
          Не загружено: {task.detail ?? "неизвестная ошибка"}
        </span>
      ) : null}
      {task.phase === "cancelled" ? (
        <span className="upload-task-cancelled">Загрузка отменена</span>
      ) : null}
    </li>
  );
}

/**
 * The composer's upload affordance: a compact "Выбрать файл" button, a drop
 * area for the whole composer, and one progress row per file (spec §B).
 *
 * Uploads belong to a session, so without one the control is disabled and says
 * why. Nothing is enforced here: the server owns the size cap and the name
 * rules, and its `detail` is what the user reads on failure.
 */
export function UploadZone({ sessionId }: { sessionId: string | null }) {
  const [{ tasks, hasCompleted }, dispatch] = useReducer(uploadZoneReducer, EMPTY_UPLOAD_ZONE);
  const [dragActive, setDragActive] = useState(false);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const listRef = useRef<HTMLUListElement | null>(null);
  const tasksRef = useRef(tasks);
  tasksRef.current = tasks;
  const controllers = useRef(new Map<number, AbortController>());
  const nextId = useRef(1);
  const previousSession = useRef(sessionId);
  const hintId = useId();

  const enqueue = useCallback(
    (files: File[]) => {
      if (!sessionId) return;
      for (const file of files) {
        const id = nextId.current;
        nextId.current += 1;
        const controller = new AbortController();
        controllers.current.set(id, controller);
        void runUpload(sessionId, file, id, dispatch, controller).then((result) => {
          controllers.current.delete(id);
          if (result) notifyUploadsChanged();
        });
      }
    },
    [sessionId],
  );

  const cancel = useCallback((id: number) => {
    controllers.current.get(id)?.abort();
  }, []);

  const dismiss = useCallback((id: number) => {
    dispatch({ type: "dismiss", ids: [id] });
  }, []);

  // A finished notice is a transient receipt: it leaves on its own, unless the
  // keyboard focus is inside the list (then the tick is skipped, not the row).
  const settled = tasks.some((task) => task.phase === "done" || task.phase === "cancelled");
  useEffect(() => {
    if (!settled) return;
    return startAutoHide({
      tasks: () => tasksRef.current,
      focusInside: () => {
        const list = listRef.current;
        const active = document.activeElement;
        return Boolean(list && active && list.contains(active));
      },
      dismiss: (ids) => dispatch({ type: "dismiss", ids }),
    });
  }, [settled]);

  // Drag and drop belongs to the composer, not to the little button: the whole
  // input area accepts a file, which is where a user aims the drop. The native
  // listeners keep that contract inside this component.
  useEffect(() => {
    const zone = rootRef.current;
    if (!zone) return;
    const form = zone.closest<HTMLElement>("form.composer") ?? zone;
    let depth = 0;
    const hasFiles = (event: DragEvent) =>
      Array.from(event.dataTransfer?.types ?? []).includes("Files");
    const mark = (active: boolean) => {
      setDragActive(active);
      form.toggleAttribute("data-upload-drop", active);
    };
    const onEnter = (event: DragEvent) => {
      if (!hasFiles(event)) return;
      depth += 1;
      mark(true);
    };
    const onOver = (event: DragEvent) => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      if (event.dataTransfer) event.dataTransfer.dropEffect = sessionId ? "copy" : "none";
    };
    const onLeave = (event: DragEvent) => {
      if (!hasFiles(event)) return;
      depth = Math.max(0, depth - 1);
      if (depth === 0) mark(false);
    };
    const onDrop = (event: DragEvent) => {
      // Always swallow the drop: without preventDefault the browser navigates
      // to the file and the draft message is gone.
      event.preventDefault();
      depth = 0;
      mark(false);
      if (!sessionId) return;
      enqueue(Array.from(event.dataTransfer?.files ?? []));
    };
    form.addEventListener("dragenter", onEnter);
    form.addEventListener("dragover", onOver);
    form.addEventListener("dragleave", onLeave);
    form.addEventListener("drop", onDrop);
    return () => {
      form.removeEventListener("dragenter", onEnter);
      form.removeEventListener("dragover", onOver);
      form.removeEventListener("dragleave", onLeave);
      form.removeEventListener("drop", onDrop);
      form.removeAttribute("data-upload-drop");
    };
  }, [enqueue, sessionId]);

  // An upload belongs to the session it started in: switching sessions aborts
  // the in-flight files instead of writing them into the next one.
  useEffect(() => {
    if (previousSession.current === sessionId) return;
    previousSession.current = sessionId;
    for (const controller of controllers.current.values()) controller.abort();
    controllers.current.clear();
    dispatch({ type: "clear" });
  }, [sessionId]);

  const [promoteState, setPromoteState] = useState<{
    phase: "idle" | "busy" | "done" | "error";
    detail?: string;
  }>({ phase: "idle" });

  // The uploads become the session's input directory: the analysis then runs on
  // what the user just dropped, instead of on a path typed into a picker.
  const promote = useCallback(async () => {
    if (!sessionId) return;
    setPromoteState({ phase: "busy" });
    try {
      const result = await api.promoteUploads(sessionId);
      setPromoteState({ phase: "done", detail: `${result.data_dir} · ${result.files} файл(ов)` });
      notifyUploadsChanged();
    } catch (reason) {
      const detail = reason instanceof Error ? reason.message : "не удалось подготовить данные";
      setPromoteState({ phase: "error", detail });
    }
  }, [sessionId]);

  const live = useMemo(() => {
    const active = tasks.find((task) => task.phase === "uploading");
    if (active) return `Загружаю ${active.name}`;
    const last = tasks[tasks.length - 1];
    if (!last) return "";
    if (last.phase === "done") return `${last.name} загружен`;
    if (last.phase === "error") return `${last.name}: ошибка — ${last.detail ?? ""}`;
    if (last.phase === "cancelled") return `${last.name}: загрузка отменена`;
    return "";
  }, [tasks]);

  const disabled = !sessionId;
  const oversized = tasks.some((task) => isOversized(task.size));

  return (
    <div className="upload-zone" ref={rootRef} role="group" aria-label="Загрузка файлов">
      <Button
        variant="ghost"
        size="sm"
        disabled={disabled}
        onClick={() => inputRef.current?.click()}
        aria-describedby={hintId}
      >
        <Icon name="plus" size={14} /> Выбрать файл
      </Button>
      <input
        ref={inputRef}
        type="file"
        multiple
        hidden
        tabIndex={-1}
        aria-label="Файлы для загрузки"
        onChange={(event) => {
          const files = Array.from(event.target.files ?? []);
          // Reset first: picking the same file twice must fire onChange again.
          event.target.value = "";
          enqueue(files);
        }}
      />
      <span
        className="upload-zone-hint"
        id={hintId}
        title={disabled ? "Файлы загружаются в сессию: сначала создайте анализ." : undefined}
      >
        {disabled ? "Загрузка — в сессии" : "или перетащите файлы в поле ввода"}
      </span>
      {oversized ? (
        <p className="upload-zone-warn">
          Файл больше 2 ГБ: сервер может отклонить загрузку (лимит задаёт LOOM_UPLOAD_MAX_MB).
        </p>
      ) : null}
      {tasks.length > 0 ? (
        <ul className="upload-tasks" aria-label="Загрузки" ref={listRef}>
          {tasks.map((task) => (
            <UploadTaskRow key={task.id} task={task} onCancel={cancel} onDismiss={dismiss} />
          ))}
        </ul>
      ) : null}
      {sessionId && hasCompleted ? (
        <div className="upload-promote">
          <Button
            size="sm"
            variant="ghost"
            disabled={promoteState.phase === "busy"}
            onClick={() => void promote()}
          >
            {promoteState.phase === "busy" ? "Готовлю папку данных…" : "Сделать папкой данных"}
          </Button>
          {promoteState.phase === "done" ? (
            <span className="upload-zone-hint mono">{promoteState.detail}</span>
          ) : null}
          {promoteState.phase === "error" ? (
            <span className="upload-task-error" role="alert">
              {promoteState.detail}
            </span>
          ) : null}
        </div>
      ) : null}
      <p className="sr-only" role="status" aria-live="polite">
        {live}
      </p>
      {dragActive ? (
        <div className="upload-drop-overlay" aria-hidden="true">
          <Icon name="archive" size={18} />
          Отпустите файлы — загружу в сессию
        </div>
      ) : null}
    </div>
  );
}
