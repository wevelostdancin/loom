/**
 * Application store — one mutable snapshot + `useSyncExternalStore`.
 *
 * Deliberately small: there is no Redux/zustand dependency, because the only
 * shared state is "which session is open", its journal, and the auth mode.
 * Server data is never mirrored beyond the current session; lists are refetched
 * when they can have changed.
 */

import { useSyncExternalStore } from "react";

import { ApiError, api, type SessionQuery } from "../api/client";
import type {
  ArtifactItem,
  AuthMe,
  CostSummary,
  Pending,
  SessionDetail,
  SessionEvent,
  SessionStatus,
  SessionSummary,
  TabKey,
} from "../api/types";
import { foldEvents, type FoldResult } from "../lib/events";
import { plural } from "../lib/format";
import { streamSession } from "../lib/sse";

export interface Toast {
  id: number;
  text: string;
  tone: "info" | "success" | "error";
}

export interface AppState {
  booted: boolean;
  auth: AuthMe | null;
  authError: string | null;
  sessions: SessionSummary[];
  sessionsTotal: number;
  /** Server-side rows consumed; distinct from `sessions.length` after dedupe. */
  sessionsOffset: number;
  sessionsLoading: boolean;
  sessionsLoadingMore: boolean;
  filter: { status?: SessionStatus; q: string };
  currentId: string | null;
  current: SessionDetail | null;
  events: SessionEvent[];
  lastSeq: number;
  fold: FoldResult | null;
  connected: boolean;
  loadingSession: boolean;
  tab: TabKey;
  sidebarOpen: boolean;
  report: string | null;
  reportLoading: boolean;
  cost: CostSummary | null;
  artifacts: ArtifactItem[];
  toasts: Toast[];
}

const initial: AppState = {
  booted: false,
  auth: null,
  authError: null,
  sessions: [],
  sessionsTotal: 0,
  sessionsOffset: 0,
  sessionsLoading: false,
  sessionsLoadingMore: false,
  filter: { q: "" },
  currentId: null,
  current: null,
  events: [],
  lastSeq: 0,
  fold: null,
  connected: false,
  loadingSession: false,
  tab: "transcript",
  sidebarOpen: false,
  report: null,
  reportLoading: false,
  cost: null,
  artifacts: [],
  toasts: [],
};

let state: AppState = initial;
const listeners = new Set<() => void>();
let toastSeq = 0;

function set(patch: Partial<AppState> | ((previous: AppState) => Partial<AppState>)): void {
  state = { ...state, ...(typeof patch === "function" ? patch(state) : patch) };
  for (const listener of listeners) listener();
}

export function getState(): AppState {
  return state;
}

export function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** Subscribe a component to the whole snapshot (small app, cheap renders). */
export function useAppState(): AppState {
  return useSyncExternalStore(subscribe, getState, getState);
}

function toast(text: string, tone: Toast["tone"] = "info"): void {
  const id = ++toastSeq;
  set((previous) => ({ toasts: [...previous.toasts, { id, text, tone }] }));
  setTimeout(() => actions.dismissToast(id), tone === "error" ? 8000 : 4000);
}

function isTerminal(status: SessionStatus | undefined): boolean {
  return status === "done" || status === "failed" || status === "cancelled";
}

let stopStream: (() => void) | null = null;

function parseHash(): { sessionId: string | null; tab: TabKey } {
  const match = /^#\/s\/([^/?#]+)(?:\/(transcript|graph|report|cost))?/.exec(window.location.hash);
  if (!match) return { sessionId: null, tab: "transcript" };
  return {
    sessionId: decodeURIComponent(match[1] ?? ""),
    tab: (match[2] as TabKey | undefined) ?? "transcript",
  };
}

function writeHash(sessionId: string | null, tab: TabKey): void {
  const next = sessionId ? `#/s/${encodeURIComponent(sessionId)}/${tab}` : "";
  if (window.location.hash !== next) {
    window.history.replaceState(null, "", next || window.location.pathname);
  }
}

/** Monotonic token: every open/reset invalidates earlier async continuations. */
let openGeneration = 0;

/** Invalidation token for the session list (refresh/filter/page loads). */
let listGeneration = 0;

/** Page size for the session browser; "load more" appends the next page. */
const SESSIONS_PAGE_SIZE = 60;

const BOOTSTRAP_PREFIX = "#token=";

/** Read ``#token=…`` once, clear it from the address bar, and return the value.
 *
 * The fragment never leaves the browser: unlike ``?token=…`` it is absent from
 * access logs, proxy logs and the Referer header.
 */
function takeBootstrapToken(): string | null {
  const hash = window.location.hash;
  if (!hash.startsWith(BOOTSTRAP_PREFIX)) return null;
  const token = decodeURIComponent(hash.slice(BOOTSTRAP_PREFIX.length));
  window.history.replaceState(null, "", window.location.pathname + window.location.search);
  return token || null;
}

export const actions = {
  dismissToast(id: number): void {
    set((previous) => ({ toasts: previous.toasts.filter((item) => item.id !== id) }));
  },

  toast,

  async boot(): Promise<void> {
    window.addEventListener("hashchange", () => {
      // A pasted launch link reloads nothing, so the token arrives as a hash
      // change; exchange it before treating the rest as a route.
      const bootstrap = takeBootstrapToken();
      if (bootstrap) {
        void actions.login(bootstrap);
        return;
      }
      const { sessionId, tab } = parseHash();
      if (sessionId && sessionId !== getState().currentId) {
        void actions.openSession(sessionId, { tab });
      } else if (tab !== getState().tab) {
        void actions.setTab(tab);
      }
    });

    const bootstrap = takeBootstrapToken();
    if (bootstrap) {
      // A launch link (``/#token=…``) authenticates and opens the requested
      // session; failing that the login form stays with the error message.
      await actions.login(bootstrap);
      set({ booted: true });
      return;
    }

    try {
      const auth = await api.me();
      set({ auth, booted: true });
      if (!auth.authenticated) return;
      await actions.refreshSessions();
      const { sessionId, tab } = parseHash();
      if (sessionId) await actions.openSession(sessionId, { tab });
      else set({ tab });
    } catch (error) {
      set({
        booted: true,
        auth: { authenticated: false, open_mode: false, cookie: "loom_session" },
        authError: error instanceof Error ? error.message : String(error),
      });
    }
  },

  async login(token: string): Promise<boolean> {
    set({ authError: null });
    try {
      const result = await api.login(token);
      set({ auth: { authenticated: true, open_mode: result.open_mode, cookie: "loom_session" } });
      await actions.refreshSessions();
      const { sessionId } = parseHash();
      if (sessionId) await actions.openSession(sessionId);
      return true;
    } catch (error) {
      const message =
        error instanceof ApiError && error.status === 401
          ? "Неверный токен доступа"
          : error instanceof Error
            ? error.message
            : String(error);
      set({ authError: message });
      return false;
    }
  },

  async logout(): Promise<void> {
    stopStream?.();
    stopStream = null;
    try {
      await api.logout();
    } catch {
      // Logging out locally is enough; the cookie is HttpOnly and expires.
    }
    set({ ...initial, booted: true });
    writeHash(null, "transcript");
  },

  async refreshSessions(): Promise<void> {
    const { filter } = getState();
    const generation = ++listGeneration;
    set({ sessionsLoading: true });
    try {
      const query: SessionQuery = {
        limit: SESSIONS_PAGE_SIZE,
        q: filter.q || undefined,
        status: filter.status,
      };
      const page = await api.sessions(query);
      if (generation !== listGeneration) return;
      set({
        sessions: page.items,
        sessionsTotal: page.total,
        sessionsOffset: page.offset + page.items.length,
        sessionsLoadingMore: false,
      });
    } catch (error) {
      if (generation !== listGeneration) return;
      if (error instanceof ApiError && error.status === 401) {
        set({ auth: { authenticated: false, open_mode: false, cookie: "loom_session" } });
      } else {
        toast(error instanceof Error ? error.message : String(error), "error");
      }
    } finally {
      if (generation === listGeneration) {
        // A filter change invalidates the old page; own its spinner too.
        set({ sessionsLoading: false, sessionsLoadingMore: false });
      }
    }
  },

  async loadMoreSessions(): Promise<void> {
    const state = getState();
    if (state.sessionsLoading || state.sessionsLoadingMore) return;
    if (state.sessionsOffset >= state.sessionsTotal) return;
    const generation = listGeneration;
    const { filter } = state;
    set({ sessionsLoadingMore: true });
    try {
      const page = await api.sessions({
        limit: SESSIONS_PAGE_SIZE,
        offset: state.sessionsOffset,
        q: filter.q || undefined,
        status: filter.status,
      });
      // A filter change (or a refresh) while this page was in flight makes it
      // stale: appending it would mix rows from two different queries.
      if (generation !== listGeneration) return;
      const previous = getState();
      const seen = new Set(previous.sessions.map((item) => item.session_id));
      const appended = page.items.filter((item) => !seen.has(item.session_id));
      set({
        sessions: [...previous.sessions, ...appended],
        sessionsTotal: page.total,
        sessionsOffset: page.items.length === 0 ? page.total : page.offset + page.items.length,
      });
    } catch (error) {
      if (generation !== listGeneration) return;
      if (error instanceof ApiError && error.status === 401) {
        set({ auth: { authenticated: false, open_mode: false, cookie: "loom_session" } });
      } else {
        toast(error instanceof Error ? error.message : String(error), "error");
      }
    } finally {
      if (generation === listGeneration) set({ sessionsLoadingMore: false });
    }
  },

  toggleSidebar(open?: boolean): void {
    set((previous) => ({ sidebarOpen: open ?? !previous.sidebarOpen }));
  },

  setQuery(q: string): void {
    set((previous) => ({ filter: { ...previous.filter, q } }));
    void actions.refreshSessions();
  },

  setStatusFilter(status?: SessionStatus): void {
    set((previous) => ({ filter: { ...previous.filter, status } }));
    void actions.refreshSessions();
  },

  resetSession(): void {
    openGeneration += 1;
    stopStream?.();
    stopStream = null;
    writeHash(null, "transcript");
    set({
      currentId: null,
      current: null,
      events: [],
      lastSeq: 0,
      fold: null,
      connected: false,
      report: null,
      cost: null,
      artifacts: [],
      tab: "transcript",
      sidebarOpen: false,
    });
  },

  async openSession(sessionId: string, options: { tab?: TabKey } = {}): Promise<void> {
    const generation = ++openGeneration;
    // Any await below may outlive the click that started it; every commit
    // checks that this session is still the one on screen.
    const stale = (): boolean =>
      generation !== openGeneration || getState().currentId !== sessionId;
    stopStream?.();
    stopStream = null;
    const tab = options.tab ?? getState().tab;
    writeHash(sessionId, tab);
    set({
      sidebarOpen: false,
      currentId: sessionId,
      current: null,
      events: [],
      lastSeq: 0,
      fold: null,
      loadingSession: true,
      report: null,
      cost: null,
      artifacts: [],
      tab,
      connected: false,
    });
    try {
      const detail = await api.session(sessionId);
      if (stale()) return;
      const events: SessionEvent[] = [];
      let after = 0;
      let truncated = false;
      // Replay is bounded: a pathological journal must not freeze the tab. Ten
      // pages cover 5 000 events; beyond that the stream resumes from the last
      // loaded seq and the gap is surfaced instead of silently hidden.
      for (let page = 0; page < 10; page += 1) {
        const journal = await api.journal(sessionId, after, 500);
        if (stale()) return;
        events.push(...journal.events);
        const last = journal.events.at(-1);
        if (!journal.has_more) break;
        if (!last || page === 9) {
          truncated = true;
          break;
        }
        after = last.seq;
      }
      if (truncated) {
        toast("Журнал длиннее 5000 событий — остаток догружается потоком", "info");
      }
      if (stale()) return;
      const fold = foldEvents(events, detail.pending);
      set({
        current: detail,
        events,
        fold,
        lastSeq: events.at(-1)?.seq ?? 0,
        loadingSession: false,
        artifacts: detail.artifacts,
        cost: detail.cost,
      });
      // After a truncated replay the stream still has to run: it delivers the
      // skipped tail (and, for a terminal session, the final verdict/done).
      if (truncated || !isTerminal(detail.session.status)) actions.connect(sessionId);
      if (tab === "report" && detail.session.has_report) void actions.loadReport();
    } catch (error) {
      if (stale()) return;
      set({ loadingSession: false });
      if (error instanceof ApiError && error.status === 401) {
        set({ auth: { authenticated: false, open_mode: false, cookie: "loom_session" } });
      } else if (error instanceof ApiError && error.status === 404) {
        toast(`Сессия ${sessionId.slice(0, 8)} не найдена`, "error");
      } else {
        toast(error instanceof Error ? error.message : String(error), "error");
      }
    }
  },

  connect(sessionId: string): void {
    const generation = openGeneration;
    // A stream is tied to the session that opened it: late frames and late
    // closes from a previous session must not touch the current state.
    const isCurrent = (): boolean =>
      generation === openGeneration && getState().currentId === sessionId;
    stopStream?.();
    stopStream = streamSession(sessionId, getState().lastSeq, {
      onOpen: () => {
        if (isCurrent()) set({ connected: true });
      },
      onReconnect: () => {
        if (isCurrent()) set({ connected: false });
      },
      onEvent: (event) => {
        if (!isCurrent()) return;
        const previous = getState();
        if (event.seq <= previous.lastSeq) return;
        const events = [...previous.events, event];
        const fold = foldEvents(events, previous.current?.pending);
        const status: SessionStatus =
          event.kind === "done"
            ? fold.error
              ? "failed"
              : (event.payload.status as SessionStatus) === "cancelled"
                ? "cancelled"
                : "done"
            : event.kind === "error"
              ? "failed"
              : event.kind === "hitl_pending"
                ? "waiting_hitl"
                : (previous.current?.session.status ?? "running");
        const current = previous.current
          ? { ...previous.current, session: { ...previous.current.session, status } }
          : null;
        set({
          events,
          fold,
          lastSeq: event.seq,
          current,
          connected: true,
        });
      },
      onClose: (reason) => {
        if (!isCurrent()) return;
        set({ connected: false });
        if (reason === "forbidden") {
          set({ auth: { authenticated: false, open_mode: false, cookie: "loom_session" } });
          return;
        }
        void actions.refreshDetail();
        void actions.refreshSessions();
      },
    });
  },

  async refreshDetail(): Promise<void> {
    const sessionId = getState().currentId;
    if (!sessionId) return;
    const generation = openGeneration;
    try {
      const detail = await api.session(sessionId);
      if (generation !== openGeneration || getState().currentId !== sessionId) return;
      set({
        current: detail,
        artifacts: detail.artifacts,
        cost: detail.cost,
      });
    } catch {
      // The detail refresh is a reconciliation step; the stream stays usable.
    }
  },

  async setTab(tab: TabKey): Promise<void> {
    const sessionId = getState().currentId;
    const generation = openGeneration;
    set({ tab });
    writeHash(sessionId, tab);
    if (tab === "report" && !getState().report) await actions.loadReport();
    if (tab === "cost" && !getState().cost && sessionId) {
      try {
        const cost = await api.cost(sessionId);
        if (generation === openGeneration && getState().currentId === sessionId) set({ cost });
      } catch {
        // Cost is optional until the run settles.
      }
    }
  },

  async loadReport(): Promise<void> {
    const sessionId = getState().currentId;
    if (!sessionId) return;
    const generation = openGeneration;
    const stale = (): boolean =>
      generation !== openGeneration || getState().currentId !== sessionId;
    set({ reportLoading: true });
    try {
      const report = await api.report(sessionId);
      if (stale()) return;
      set({ report });
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) {
        set({ report: null });
      } else {
        toast(error instanceof Error ? error.message : String(error), "error");
      }
    } finally {
      if (!stale()) set({ reportLoading: false });
    }
  },

  async sendTask(input: { taskText?: string; analysisYaml?: string }): Promise<void> {
    try {
      const created = await api.createSession({
        task_text: input.taskText,
        analysis_yaml: input.analysisYaml,
      });
      await api.submitTask(created.session_id, {
        task_text: input.taskText,
        analysis_yaml: input.analysisYaml,
      });
      await actions.refreshSessions();
      await actions.openSession(created.session_id);
      toast("Анализ поставлен в очередь", "success");
    } catch (error) {
      toast(error instanceof Error ? error.message : String(error), "error");
    }
  },

  async answerPending(
    decision: "approve" | "reject",
    options: { comment?: string; choice?: string } = {},
  ): Promise<void> {
    const { currentId, fold, current } = getState();
    const pending: Pending | null = fold?.pending ?? current?.pending ?? null;
    if (!currentId || !pending) return;
    try {
      if (decision === "approve") {
        const content =
          pending.type === "pipeline_choice"
            ? { pipeline: options.choice ?? firstCandidate(pending) }
            : {};
        await api.approve(currentId, pending.type, content);
      } else {
        await api.reject(
          currentId,
          pending.type,
          options.comment?.trim() || "Отклонено оператором",
        );
      }
      await actions.refreshDetail();
      set((previous) => ({
        fold: previous.fold ? { ...previous.fold, pending: null } : previous.fold,
      }));
      if (!getState().connected) actions.connect(currentId);
    } catch (error) {
      toast(error instanceof Error ? error.message : String(error), "error");
    }
  },

  async batchCreate(yamlText: string): Promise<string | null> {
    const documents = yamlText
      .split(/^---$/m)
      .map((chunk) => chunk.trim())
      .filter(Boolean);
    if (documents.length === 0) {
      toast("Вставьте хотя бы один analysis.yaml", "error");
      return null;
    }
    try {
      const result = await api.createBatch(documents);
      toast(
        `Партия создана: ${result.session_ids.length} ${plural(
          result.session_ids.length,
          "сессия",
          "сессии",
          "сессий",
        )}`,
        "success",
      );
      await actions.refreshSessions();
      return result.batch_id;
    } catch (error) {
      toast(error instanceof Error ? error.message : String(error), "error");
      return null;
    }
  },
};

/** First candidate of a `pipeline_choice` gate (the Gradio default too). */
export function firstCandidate(pending: Pending): string {
  const content = pending.content;
  if (content && typeof content === "object" && "candidates" in content) {
    const candidates = (content as { candidates?: unknown }).candidates;
    if (Array.isArray(candidates) && typeof candidates[0] === "string") return candidates[0];
  }
  return "";
}

export function candidates(pending: Pending): string[] {
  const content = pending.content;
  if (content && typeof content === "object" && "candidates" in content) {
    const value = (content as { candidates?: unknown }).candidates;
    if (Array.isArray(value))
      return value.filter((item): item is string => typeof item === "string");
  }
  return [];
}
