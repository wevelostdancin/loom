/**
 * Application store — one mutable snapshot + `useSyncExternalStore`.
 *
 * Deliberately small: there is no Redux/zustand dependency, because the only
 * shared state is "which session is open", its journal, and the auth mode.
 * Server data is never mirrored beyond the current session; lists are refetched
 * when they can have changed.
 */

import { useRef, useSyncExternalStore } from "react";

import { ApiError, api, type SessionQuery } from "../api/client";
import type {
  AgentMode,
  ArtifactItem,
  AuthMe,
  CostSummary,
  Goal,
  HitlProfile,
  InboxItem,
  LoginInput,
  PasswordChangeInput,
  Pending,
  PilotStatus,
  RunMode,
  SessionDetail,
  SessionEvent,
  SessionStatus,
  SessionSummary,
  SetupInput,
  TabKey,
  TodoItem,
} from "../api/types";
import { appendDraft, resetDraft } from "../lib/draft";
import { agentModeRequest, tabForSession } from "../lib/mode";
import { MIN_PASSWORD_LENGTH } from "../lib/password";
import { foldEvents, settlesDraft, type FoldResult } from "../lib/events";
import { streamSession } from "../lib/sse";

export interface Toast {
  id: number;
  text: string;
  tone: "info" | "success" | "error";
}

/** Live events kept in memory (the journal replay is capped at 5 000 too). */
const MAX_LIVE_EVENTS = 5000;

/** Event kinds that can only follow a resolved approval gate. */
const GATE_CLEARING_KINDS = new Set([
  "stage",
  "agent_step",
  "done",
  "error",
  // A resolved gate is not waiting: the drive may pause again before any
  // stage/agent frame arrives, and keeping the old card would show a decision
  // the agent (or another tab) already made.
  "hitl_resolved",
]);

/**
 * Decide what the fold should treat as the authoritative pending gate.
 *
 * `undefined` lets the journal decide, `null` asserts "no gate", a gate
 * object pins one. A new `hitl_pending` frame must rebuild the gate from
 * scratch; a progress frame after a gate proves it was resolved elsewhere
 * (another tab, the CLI) and clears it; everything else keeps the current
 * state so a pause is not lost between the gate and the resume.
 */
export function nextPendingSeed(
  previous: Pending | null | undefined,
  kind: string,
): Pending | null | undefined {
  if (kind === "hitl_pending") return undefined;
  if (GATE_CLEARING_KINDS.has(kind)) return null;
  // Preserve the explicit null: "no gate" is a decision, not a reason to let
  // the journal resurrect an old hitl_pending on the next frame.
  return previous;
}

function storedNumber(key: string, fallback: number, min: number, max: number): number {
  if (typeof window === "undefined") return fallback;
  try {
    const raw = Number(window.localStorage?.getItem(key));
    if (!Number.isFinite(raw) || raw <= 0) return fallback;
    return Math.min(max, Math.max(min, raw));
  } catch {
    return fallback;
  }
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
  inbox: InboxItem[];
  inboxLoading: boolean;
  pilot: PilotStatus | null;
  ready: { ok: boolean; detail: string } | null;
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
  sidebarWidth: number;
  paletteOpen: boolean;
  report: string | null;
  reportLoading: boolean;
  cost: CostSummary | null;
  artifacts: ArtifactItem[];
  toasts: Toast[];
  /** Quiet counter of operator messages waiting for the next step (steer). */
  steerQueued: number;
  /** Active goal of the open session; the bar above the composer shows only this. */
  goal: Goal | null;
  /** Agent-written checklist (`todo_write`); read-only checkboxes in the UI. */
  todos: TodoItem[];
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
  inbox: [],
  inboxLoading: false,
  pilot: null,
  ready: null,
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
  sidebarWidth: storedNumber("loom-sidebar-w", 280, 264, 420),
  paletteOpen: false,
  report: null,
  reportLoading: false,
  cost: null,
  artifacts: [],
  toasts: [],
  steerQueued: 0,
  goal: null,
  todos: [],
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

/**
 * Subscribe to one slice of the store.
 *
 * useAppState re-renders on every snapshot, and a streaming session produces
 * one snapshot per SSE frame: the sidebar, the header and the inspector all
 * re-rendered for a token only the transcript needed. A selector keeps the
 * previous value while it is Object.is-equal, so a component re-renders only
 * when the slice it reads actually changed.
 *
 * The selector must return a primitive or a reference the store already
 * holds: a selector that builds a new object or array on every call returns a
 * fresh snapshot each time and loops. Derive such shapes with useMemo over a
 * selected slice instead.
 */
export function useAppSelector<T>(selector: (state: AppState) => T): T {
  const cache = useRef<{ state: AppState; value: T } | null>(null);
  const getSnapshot = (): T => {
    const current = getState();
    const cached = cache.current;
    if (cached !== null && cached.state === current) return cached.value;
    const value = selector(current);
    if (cached !== null && Object.is(cached.value, value)) {
      // Keep the previous reference so React sees an unchanged snapshot.
      cache.current = { state: current, value: cached.value };
      return cached.value;
    }
    cache.current = { state: current, value };
    return value;
  };
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
}

function toast(text: string, tone: Toast["tone"] = "info"): void {
  const id = ++toastSeq;
  set((previous) => ({ toasts: [...previous.toasts, { id, text, tone }] }));
  setTimeout(() => actions.dismissToast(id), tone === "error" ? 8000 : 4000);
}

/** Auth snapshot of a signed-out tab: no cookie yet, or one that has expired. */
function signedOut(): AuthMe {
  return {
    ok: true,
    authenticated: false,
    open_mode: false,
    auth_required: true,
    username: null,
    setup_required: false,
    password_login: false,
  };
}

function expireSession(): void {
  set({ auth: signedOut(), authError: "Сессия истекла — войдите снова" });
}

/** What the SPA must show for the current `/auth/me` answer. */
export type AuthMode = "session" | "open" | "password" | "setup";

/**
 * Decide the gate from the Task 3 fields, not from `authenticated` alone: on
 * loopback the server needs no password (`open_mode`, spec §3.2) and keeps
 * `authenticated: false`, while `auth_required` is the explicit "ask for a
 * password" flag of a remote client. Anything unknown asks for a password.
 *
 * `setup_required` outranks the other flags: the server sets it only when it
 * wants the first-run card, and that state can coexist with open mode (a
 * loopback first launch) or with an authenticated caller. Trusting the flag
 * keeps the SPA right whichever gate the backend picks, and a server that omits
 * it (an older build) keeps the password/open behaviour below.
 */
export function authMode(auth: AuthMe | null): AuthMode {
  if (auth?.setup_required === true) return "setup";
  if (auth?.authenticated) return "session";
  if (auth && !auth.auth_required && auth.open_mode) return "open";
  return "password";
}

/**
 * Whether the shell's background work (the global event stream and the update
 * check) may start. It hangs on `authMode`, not on `authenticated`: loopback
 * answers `authenticated: false, open_mode: true`, and gating on
 * `authenticated` alone left the main development path without a stream and
 * without update checks.
 */
export function shellUnlocked(auth: AuthMe | null): boolean {
  const mode = authMode(auth);
  // The setup card is a gate like the password card: there is no shell data to
  // refresh until the account exists and the session is established.
  return mode === "session" || mode === "open";
}

function isTerminal(status: SessionStatus | undefined): boolean {
  return status === "done" || status === "failed" || status === "refused" || status === "cancelled";
}

/** Status implied by a terminal `done` frame; a fold error still wins. */
function doneStatus(payload: Record<string, unknown>, foldError: string | null): SessionStatus {
  if (foldError) return "failed";
  const hint = payload.status as SessionStatus | undefined;
  return hint === "cancelled" || hint === "refused" ? hint : "done";
}

let stopStream: (() => void) | null = null;

/** Last streamed-delta seq applied to the draft (deltas never enter the fold). */
let draftSeq = 0;

function safeDecode(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

function parseHash(): { sessionId: string | null; tab: TabKey } {
  const match =
    /^#\/s\/([^/?#]+)(?:\/(transcript|report|cost|corpus|hypotheses|artifacts|journal))?(?:\?node=[^&]+)?/.exec(
      window.location.hash,
    );
  if (!match) return { sessionId: null, tab: "transcript" };
  return {
    sessionId: safeDecode(match[1] ?? ""),
    // A legacy `graph` deep link (and any `?node=` tail) opens the transcript.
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
  const token = safeDecode(hash.slice(BOOTSTRAP_PREFIX.length));
  window.history.replaceState(null, "", window.location.pathname + window.location.search);
  return token || null;
}

/** Fetch everything the shell needs once access is granted. */
async function loadShell(): Promise<void> {
  await actions.refreshSessions();
  void actions.refreshInbox();
  void actions.refreshPilot();
  void actions.refreshReady();
  const { sessionId } = parseHash();
  if (sessionId) await actions.openSession(sessionId);
}

/**
 * Re-read `/auth/me` after the server's state changed under us (another tab
 * created the account). A failed probe leaves the previous snapshot in place:
 * the caller still has a card to show.
 */
async function probeAuth(): Promise<void> {
  try {
    set({ auth: await api.me() });
  } catch {
    // Keep the current gate; the inline message already explains the state.
  }
}

/** Load the shell after a sign-in: remember the identity, then fetch its data. */
async function completeLogin(auth: AuthMe): Promise<void> {
  set({ auth });
  // The actor is attribution for the audit trail; the login itself already
  // succeeded, so a failed probe must not turn into a login failure.
  try {
    const me = await api.me();
    if (me?.authenticated) set({ auth: me });
  } catch {
    // Keep the synthesized auth state above.
  }
  await loadShell();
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
        void actions.loginWithToken(bootstrap);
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
      await actions.loginWithToken(bootstrap);
      set({ booted: true });
      return;
    }

    try {
      const auth = await api.me();
      set({ auth, booted: true });
      // The open-mode card waits for "Продолжить" and the setup card for a
      // created account: no shell data is fetched behind either gate.
      if (authMode(auth) !== "session") return;
      await actions.refreshSessions();
      void actions.refreshInbox();
      void actions.refreshPilot();
      void actions.refreshReady();
      const { sessionId, tab } = parseHash();
      if (sessionId) await actions.openSession(sessionId, { tab });
      else set({ tab });
    } catch (error) {
      set({
        booted: true,
        auth: signedOut(),
        authError: error instanceof Error ? error.message : String(error),
      });
    }
  },

  /** Password sign-in (spec §3): the cookie is set by the server, not by the SPA. */
  async login(input: LoginInput): Promise<boolean> {
    set({ authError: null });
    try {
      const result = await api.login(input);
      await completeLogin({
        ok: true,
        authenticated: true,
        open_mode: result.open_mode,
        auth_required: false,
        username: input.username,
        // A successful sign-in proves the account exists; the probe after
        // completeLogin replaces these with the server's own flags.
        setup_required: false,
        password_login: true,
      });
      return true;
    } catch (error) {
      const message =
        error instanceof ApiError && error.status === 401
          ? "Неверные имя пользователя или пароль"
          : error instanceof ApiError && error.status === 429
            ? "Слишком много попыток — повторите позже"
            : error instanceof Error
              ? error.message
              : String(error);
      set({ authError: message });
      return false;
    }
  },

  /**
   * First-run account creation (`POST /auth/setup`): the server sets the
   * session cookie, so the SPA continues exactly as after a sign-in.
   *
   * Returns the inline message on failure and null on success: the first-run
   * card owns its own error line, and the settings dialog reuses the action for
   * its "set a password" variant.
   */
  async setup(input: SetupInput): Promise<string | null> {
    try {
      const result = await api.setup(input);
      await completeLogin({
        ok: true,
        authenticated: true,
        open_mode: false,
        auth_required: false,
        username: result.username,
        setup_required: false,
        password_login: true,
      });
      return null;
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        // Another tab (or the CLI) configured the server first: the setup card
        // is stale, so re-probe and let the server's answer pick the gate.
        await probeAuth();
        // A password account sends the user to the login card; a token-only
        // deployment keeps the shell and says the password lives elsewhere.
        return getState().auth?.password_login === true
          ? "Аккаунт уже создан — войдите с паролем"
          : "Вход уже настроен на сервере — пароль задаётся вне интерфейса";
      }
      if (error instanceof ApiError && error.status === 400) {
        return `Пароль должен быть не короче ${MIN_PASSWORD_LENGTH} символов.`;
      }
      if (error instanceof ApiError && error.status === 429) {
        return "Слишком много попыток — повторите позже";
      }
      return error instanceof Error ? error.message : String(error);
    }
  },

  /** Rotate the password; null on success, otherwise the inline message. */
  async changePassword(input: PasswordChangeInput): Promise<string | null> {
    try {
      await api.changePassword(input);
      return null;
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) return "Текущий пароль неверен";
      if (error instanceof ApiError && error.status === 400) {
        return `Пароль должен быть не короче ${MIN_PASSWORD_LENGTH} символов.`;
      }
      if (error instanceof ApiError && error.status === 409) return "Вход по паролю не настроен";
      if (error instanceof ApiError && error.status === 429) {
        return "Слишком много попыток — повторите позже";
      }
      return error instanceof Error ? error.message : String(error);
    }
  },

  /** Launch link (``#token=…``) from the console: still a token for machines. */
  async loginWithToken(token: string): Promise<boolean> {
    set({ authError: null });
    try {
      const result = await api.exchangeToken(token);
      await completeLogin({
        ok: true,
        authenticated: true,
        open_mode: result.open_mode,
        auth_required: false,
        username: null,
      });
      return true;
    } catch (error) {
      set({ authError: error instanceof Error ? error.message : String(error) });
      return false;
    }
  },

  /**
   * Loopback open mode (spec §3.2): the server needs no password, so the card
   * only has to open the shell. Reloading would re-ask `/auth/me`, get the same
   * `authenticated: false` and land on this card forever.
   */
  async enterOpenMode(): Promise<void> {
    // Keep the server's password flags: an account may already exist on a
    // loopback deployment, and the settings dialog shows a different section
    // depending on whether the password can be changed or must be set.
    const current = getState().auth;
    set({
      authError: null,
      auth: {
        ok: true,
        authenticated: true,
        open_mode: true,
        auth_required: false,
        username: null,
        setup_required: false,
        password_login: current?.password_login === true,
      },
    });
    await loadShell();
  },

  async logout(): Promise<void> {
    stopStream?.();
    stopStream = null;
    try {
      await api.logout();
    } catch {
      // Logging out locally is enough; the cookie is HttpOnly and expires.
    }
    set({
      ...initial,
      booted: true,
      sidebarWidth: getState().sidebarWidth,
    });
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
        expireSession();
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
        expireSession();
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

  setSidebarWidth(width: number): void {
    const next = Math.min(420, Math.max(264, Math.round(width)));
    set({ sidebarWidth: next });
    try {
      window.localStorage?.setItem("loom-sidebar-w", String(next));
    } catch {
      // Persistence is a convenience; the in-memory value still applies.
    }
  },

  togglePalette(open?: boolean): void {
    set((previous) => ({ paletteOpen: open ?? !previous.paletteOpen }));
  },

  setQuery(q: string): void {
    set((previous) => ({ filter: { ...previous.filter, q } }));
    void actions.refreshSessions();
  },

  setStatusFilter(status?: SessionStatus): void {
    set((previous) => ({ filter: { ...previous.filter, status } }));
    void actions.refreshSessions();
  },

  clearFilters(): void {
    set({ filter: { q: "" } });
    void actions.refreshSessions();
  },

  resetSession(): void {
    openGeneration += 1;
    stopStream?.();
    stopStream = null;
    resetDraft();
    draftSeq = 0;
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
      steerQueued: 0,
      goal: null,
      todos: [],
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
    resetDraft();
    draftSeq = 0;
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
      // Reset the loading flag too: a still-in-flight loadReport() of the
      // previous session is stale and never clears it, leaving this session
      // stuck on a spinner.
      reportLoading: false,
      cost: null,
      artifacts: [],
      tab,
      connected: false,
      goal: null,
      todos: [],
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
      // The session decides which panes exist (spec §4.2): a tab carried over
      // from the previous session — the cost view of an Auto analysis, say —
      // would leave the Explore panel blank, so it falls back to the chat.
      const tab = tabForSession(getState().tab, detail.session);
      if (tab !== getState().tab) writeHash(sessionId, tab);
      set({
        current: detail,
        events,
        fold,
        lastSeq: events.at(-1)?.seq ?? 0,
        loadingSession: false,
        artifacts: detail.artifacts,
        cost: detail.cost,
        steerQueued: 0,
        tab,
      });
      // A journal that ends mid-answer keeps the draft the fold recovered, so a
      // reload during streaming does not lose the text already sent.
      draftSeq = events.at(-1)?.seq ?? 0;
      if (fold.answerDraft) appendDraft(fold.answerDraft);
      // Goal bar and checklist ride along with the session snapshot.
      await Promise.all([actions.refreshGoal(), actions.refreshTodos()]);
      if (stale()) return;
      // After a truncated replay the stream still has to run: it delivers the
      // skipped tail (and, for a terminal session, the final verdict/done).
      if (truncated || !isTerminal(detail.session.status)) actions.connect(sessionId);
      if (tab === "report" && detail.session.has_report) void actions.loadReport();
    } catch (error) {
      if (stale()) return;
      set({ loadingSession: false });
      if (error instanceof ApiError && error.status === 401) {
        expireSession();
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
        // Streamed answer chunks never enter the journal fold: they go to the
        // draft store, which repaints once per frame and re-renders only the
        // streaming block. Re-folding per token was the lag.
        if (event.kind === "answer_delta") {
          const delta = (event.payload as { text_delta?: unknown }).text_delta;
          if (typeof delta === "string" && delta && event.seq > draftSeq) {
            draftSeq = event.seq;
            appendDraft(delta);
          }
          return;
        }
        // The rest of the turn (commentary, tool calls) leaves the draft alone:
        // only a settled answer clears it. A settling frame also moves the
        // cursor past the turn's deltas, so late coalesced chunks of the same
        // answer (lower seq) cannot resurrect it through the guard above.
        if (settlesDraft(event)) {
          resetDraft();
          draftSeq = event.seq;
        }
        const previous = getState();
        if (event.seq <= previous.lastSeq) return;
        // The journal is unbounded on the server: keep the live window bounded
        // so a long run cannot grow the tab forever.
        const events = [...previous.events, event].slice(-MAX_LIVE_EVENTS);
        // The fold owns the live gate: the detail snapshot is only a seed at
        // open time. Reusing `current.pending` here would pin the UI to the
        // gate state from the moment the session was opened.
        // Keep a resolved gate suppressed for ordinary events, but let a new
        // `hitl_pending` frame build the next gate from scratch. A gate that
        // is still open produces no further graph frames, so any progress
        // frame is proof that it was resolved elsewhere (another tab, CLI).
        const fold = foldEvents(events, nextPendingSeed(previous.fold?.pending, event.kind));
        // A new step means the drive passed a boundary: the steer queue drained
        // before that model call, so nothing is waiting anymore. A finished
        // background job (`action: "job_done"`) is not a step boundary (M5) —
        // no model call happened, so the queue keeps counting.
        const stepBoundary =
          event.kind === "agent_step" &&
          (event.payload as { action?: unknown }).action !== "job_done";
        const steerQueued = stepBoundary ? 0 : previous.steerQueued;
        const status: SessionStatus =
          event.kind === "done"
            ? doneStatus(event.payload, fold.error)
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
          steerQueued,
        });
      },
      onClose: (reason) => {
        if (!isCurrent()) return;
        set({ connected: false });
        if (reason === "forbidden") {
          expireSession();
          return;
        }
        void actions.refreshDetail();
        void actions.refreshSessions();
        void actions.refreshInbox();
        // The drive may have spent its last round or closed the goal: the
        // counter is stale until the terminal close refetches it (once).
        void actions.refreshGoal();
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
      const events = getState().events;
      set({
        current: detail,
        artifacts: detail.artifacts,
        cost: detail.cost,
        // Reconcile the gate: a cancel/approve that happened elsewhere must
        // remove it even when the journal replay is truncated.
        fold: foldEvents(events, detail.pending),
      });
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        expireSession();
        return;
      }
      // The detail refresh is a reconciliation step; the stream stays usable.
    }
  },

  async setTab(tab: TabKey): Promise<void> {
    const sessionId = getState().currentId;
    const generation = openGeneration;
    // A palette command or a pasted hash can ask for an Auto pane inside an
    // Explore session; the panel would render nothing for it (spec §4.2).
    const resolved = tabForSession(tab, getState().current?.session);
    set({ tab: resolved });
    writeHash(sessionId, resolved);
    if (resolved === "report" && !getState().report) {
      // Only ask the server when a report can exist: a conversation has none,
      // and a 404 per click surfaces as a console error for no reason.
      const current = getState().current;
      if (current?.session.has_report) await actions.loadReport();
    }
    if (resolved === "cost" && !getState().cost && sessionId) {
      try {
        const cost = await api.cost(sessionId);
        if (generation === openGeneration && getState().currentId === sessionId) set({ cost });
      } catch (error) {
        if (error instanceof ApiError && error.status === 401) expireSession();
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
      if (error instanceof ApiError && error.status === 401) {
        expireSession();
        return;
      }
      if (error instanceof ApiError && error.status === 404) {
        set({ report: null });
      } else {
        toast(error instanceof Error ? error.message : String(error), "error");
      }
    } finally {
      if (!stale()) set({ reportLoading: false });
    }
  },

  async sendTask(input: {
    taskText?: string;
    analysisYaml?: string;
    mode?: RunMode;
    agentMode?: AgentMode;
    /** HITL toggle of the new session (spec §3.2); written with the hitl route. */
    hitlProfile?: HitlProfile;
    /** Research topic the session writes its corpus into (spec §4.1). */
    topicId?: string;
    dataDir?: string;
  }): Promise<string | null> {
    const agentMode = agentModeRequest(input.agentMode);
    let created: { session_id: string } | null = null;
    try {
      created = await api.createSession({
        task_text: input.taskText,
        analysis_yaml: input.analysisYaml,
        mode: input.mode,
        agent_mode: agentMode,
        data_dir: input.dataDir,
      });
      if (input.hitlProfile === "manual" && agentMode === "auto") {
        await api.setHitl(created.session_id, "manual");
      }
      if (input.topicId) await api.attachTopic(created.session_id, input.topicId);
      await api.submitTask(created.session_id, {
        task_text: input.taskText,
        analysis_yaml: input.analysisYaml,
        mode: input.mode,
        agent_mode: agentMode,
        data_dir: input.dataDir,
      });
    } catch (error) {
      // M6: the session was created but never started — compensate the
      // orphan instead of leaving a pending row the operator never queued.
      if (created) {
        await api.cancelSession(created.session_id).catch(() => undefined);
      }
      return error instanceof Error ? error.message : String(error);
    }
    await actions.refreshSessions();
    void actions.refreshInbox();
    await actions.openSession(created.session_id);
    return null;
  },

  async continueSession(sessionId: string, taskText: string): Promise<string | null> {
    try {
      const accepted = await api.continueSession(sessionId, taskText);
      if (accepted.status === "queued") {
        // A live session takes the message at its next step: quiet, no toast.
        set((previous) => ({ steerQueued: previous.steerQueued + 1 }));
        // The turn is already in the journal; follow it even if this tab was
        // not streaming (a job wake can make a terminal session live).
        if (!getState().connected) actions.connect(sessionId);
        return null;
      }
      await actions.refreshDetail();
      await actions.refreshSessions();
      if (!getState().connected) actions.connect(sessionId);
      // The turn landing in the transcript is the feedback (ui-brief §5):
      // never a toast, the failure is returned for the point of action.
      return null;
    } catch (error) {
      return error instanceof Error ? error.message : String(error);
    }
  },

  // -- flow control (spec §1.2): silent, the transcript is the feedback ------

  async pauseSession(): Promise<void> {
    const sessionId = getState().currentId;
    if (!sessionId) return;
    try {
      await api.pauseSession(sessionId);
      // The drive stops at the next step boundary: poll quietly until the
      // durable status catches up (there is no event for a stop boundary).
      for (let attempt = 0; attempt < 20; attempt += 1) {
        await actions.refreshDetail();
        if (getState().current?.session.status === "paused") return;
        await new Promise((resolve) => setTimeout(resolve, 700));
      }
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) expireSession();
    }
  },

  async resumeSession(): Promise<boolean> {
    const sessionId = getState().currentId;
    if (!sessionId) return false;
    try {
      await api.resumeSession(sessionId);
      set((previous) => ({
        current: previous.current
          ? {
              ...previous.current,
              session: { ...previous.current.session, status: "running" },
            }
          : previous.current,
      }));
      if (!getState().connected) actions.connect(sessionId);
      return true;
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) expireSession();
      return false;
    }
  },

  async steerSession(text: string): Promise<boolean> {
    const sessionId = getState().currentId;
    if (!sessionId) return false;
    try {
      await api.steerSession(sessionId, text);
      set((previous) => ({ steerQueued: previous.steerQueued + 1 }));
      // A drive can be running without this tab following it (a goal round or
      // a job wake started after the page loaded): the published user turn
      // would sit in the journal unseen until a reload. Reconnect on demand.
      if (!getState().connected) actions.connect(sessionId);
      return true;
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) expireSession();
      return false;
    }
  },

  async rewindSession(): Promise<boolean> {
    const sessionId = getState().currentId;
    if (!sessionId) return false;
    try {
      await api.rewindSession(sessionId);
      set((previous) => ({
        steerQueued: 0,
        current: previous.current
          ? {
              ...previous.current,
              session: { ...previous.current.session, status: "running" },
            }
          : previous.current,
      }));
      await actions.refreshDetail();
      await actions.refreshSessions();
      return true;
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) expireSession();
      return false;
    }
  },

  // -- hitl toggle (spec §3.2) -------------------------------------------

  /** Flip the toggle mid-session: the fact is written now, applies next step. */
  async setHitlProfile(profile: HitlProfile): Promise<string | null> {
    const sessionId = getState().currentId;
    if (!sessionId) return null;
    try {
      const result = await api.setHitl(sessionId, profile);
      set((previous) =>
        previous.current && previous.current.session.session_id === sessionId
          ? {
              current: {
                ...previous.current,
                session: { ...previous.current.session, hitl_profile: result.hitl_profile },
              },
            }
          : {},
      );
      return null;
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) expireSession();
      return error instanceof Error ? error.message : String(error);
    }
  },

  // -- goal / todos (Task 6) ---------------------------------------------
  // Mutations return an error message (or null) so the bar can show it inline
  // at the point of action — never as a toast.

  async refreshGoal(): Promise<void> {
    const sessionId = getState().currentId;
    if (!sessionId) return;
    const generation = openGeneration;
    try {
      const goal = await api.goal(sessionId);
      if (generation !== openGeneration || getState().currentId !== sessionId) return;
      set({ goal });
    } catch {
      // The goal bar is optional context; a missing endpoint must not nag.
    }
  },

  async refreshTodos(): Promise<void> {
    const sessionId = getState().currentId;
    if (!sessionId) return;
    const generation = openGeneration;
    try {
      const todos = await api.todos(sessionId);
      if (generation !== openGeneration || getState().currentId !== sessionId) return;
      set({ todos: todos.items });
    } catch {
      // Same as the goal bar: the checklist is context, not a load-bearing view.
    }
  },

  async setGoal(objective: string): Promise<string | null> {
    const sessionId = getState().currentId;
    if (!sessionId) return "Нет открытой сессии";
    try {
      const goal = await api.setGoal(sessionId, objective);
      set({ goal });
      return null;
    } catch (error) {
      return error instanceof Error ? error.message : String(error);
    }
  },

  async closeGoal(): Promise<string | null> {
    const sessionId = getState().currentId;
    if (!sessionId) return "Нет открытой сессии";
    try {
      await api.closeGoal(sessionId);
      set({ goal: null });
      return null;
    } catch (error) {
      return error instanceof Error ? error.message : String(error);
    }
  },

  /** Pause keeps the goal (and its rounds): the bar offers «Продолжить». */
  async pauseGoal(): Promise<string | null> {
    const sessionId = getState().currentId;
    if (!sessionId) return "Нет открытой сессии";
    try {
      set({ goal: await api.pauseGoal(sessionId) });
      return null;
    } catch (error) {
      return error instanceof Error ? error.message : String(error);
    }
  },

  async resumeGoal(): Promise<string | null> {
    const sessionId = getState().currentId;
    if (!sessionId) return "Нет открытой сессии";
    try {
      set({ goal: await api.resumeGoal(sessionId) });
      return null;
    } catch (error) {
      return error instanceof Error ? error.message : String(error);
    }
  },

  async refreshReady(): Promise<void> {
    try {
      const response = await fetch("/ready", { headers: { Accept: "application/json" } });
      const body = (await response.json()) as {
        status?: string;
        detail?: string;
        nextflow?: string;
        llm?: string;
      };
      set({
        ready: {
          ok: response.ok,
          detail: response.ok
            ? `Nextflow ${body.nextflow ?? "?"} · LLM ${body.llm ?? "ok"}`
            : (body.detail ?? `HTTP ${response.status}`),
        },
      });
    } catch (error) {
      set({ ready: { ok: false, detail: error instanceof Error ? error.message : String(error) } });
    }
  },

  async refreshPilot(): Promise<void> {
    try {
      const pilot = await api.pilot();
      set({ pilot });
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) expireSession();
    }
  },

  async refreshInbox(): Promise<void> {
    set({ inboxLoading: true });
    try {
      const inbox = await api.inbox();
      set({ inbox: inbox.items, inboxLoading: false });
    } catch (error) {
      set({ inboxLoading: false });
      if (error instanceof ApiError && error.status === 401) expireSession();
    }
  },

  async dismissNotification(id: number): Promise<void> {
    // Optimistic: a notice is a fact, and the row disappearing is the feedback.
    set((previous) => ({
      inbox: previous.inbox.filter((item) => item.notification_id !== id),
    }));
    try {
      await api.dismissNotification(id);
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) expireSession();
      void actions.refreshInbox();
    }
  },

  async clearNotifications(sessionId?: string): Promise<void> {
    // No sessionId = clear every notice; with one = only that session's rows.
    set((previous) => ({
      inbox: previous.inbox.filter(
        (item) =>
          item.notification_id == null || (sessionId != null && item.session_id !== sessionId),
      ),
    }));
    try {
      await api.clearNotifications(sessionId);
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) expireSession();
      void actions.refreshInbox();
    }
  },

  async startDemo(): Promise<string | null> {
    try {
      const result = await api.demo();
      await actions.refreshSessions();
      await actions.openSession(result.session_id);
      return null; // the opened demo session is the feedback, not a toast
    } catch (error) {
      return error instanceof Error ? error.message : String(error);
    }
  },

  async answerPending(
    decision: "approve" | "reject",
    options: { comment?: string; choice?: string; content?: Record<string, unknown> } = {},
  ): Promise<void> {
    const { currentId, fold, current } = getState();
    const pending: Pending | null = fold?.pending ?? current?.pending ?? null;
    if (!currentId || !pending) return;
    try {
      if (decision === "approve") {
        // The gate names the body it needs (the accept route is explicit).
        const content = { ...(options.content ?? {}) };
        await api.approve(currentId, pending.type, content);
      } else {
        await api.reject(
          currentId,
          pending.type,
          options.comment?.trim() || "Отклонено оператором",
        );
      }
      await actions.refreshDetail();
      void actions.refreshInbox();
      set((previous) => ({
        fold: previous.fold ? { ...previous.fold, pending: null } : previous.fold,
      }));
      if (!getState().connected) actions.connect(currentId);
    } catch (error) {
      toast(error instanceof Error ? error.message : String(error), "error");
    }
  },

  async stopSession(): Promise<string | null> {
    const { currentId } = getState();
    if (!currentId) return null;
    try {
      await api.cancelSession(currentId);
      await actions.refreshDetail();
      await actions.refreshSessions();
      void actions.refreshInbox();
      // The status chip is the feedback (ui-brief §5): a stop is a state
      // change, not a notification.
      return null;
    } catch (error) {
      return error instanceof Error ? error.message : String(error);
    }
  },

  async retrySession(): Promise<void> {
    const { current } = getState();
    const session = current?.session;
    const text = session?.task_text?.trim();
    const analysisYaml = current?.analysis_yaml ?? undefined;
    if (!text && !analysisYaml) {
      toast("Нет задачи или манифеста для повтора", "error");
      return;
    }
    const error = await actions.sendTask({
      taskText: text || undefined,
      analysisYaml,
      mode: session?.mode ?? "explore",
      agentMode: session?.agent_mode ?? undefined,
      dataDir: session?.data_dir ?? undefined,
    });
    // The retry button has no inline slot of its own; it keeps its error
    // surface while the successful rerun opens the new session inline.
    if (error) toast(error, "error");
  },

  async batchCreate(yamlText: string): Promise<{ batchId: string | null; error: string | null }> {
    const documents = yamlText
      .split(/^---$/m)
      .map((chunk) => chunk.trim())
      .filter(Boolean);
    if (documents.length === 0) {
      return { batchId: null, error: "Вставьте хотя бы один analysis.yaml" };
    }
    try {
      const result = await api.createBatch(documents);
      await actions.refreshSessions();
      // The refreshed batch list (with the new row selected) is the feedback.
      return { batchId: result.batch_id, error: null };
    } catch (error) {
      return {
        batchId: null,
        error: error instanceof Error ? error.message : String(error),
      };
    }
  },
};

/** First candidate of a `pipeline_choice` gate. */
function candidateName(item: unknown): string | null {
  if (typeof item === "string" && item.length > 0) return item;
  if (!item || typeof item !== "object") return null;
  const record = item as Record<string, unknown>;
  for (const key of ["name", "pipeline", "id"]) {
    const value = record[key];
    if (typeof value === "string" && value.length > 0) return value;
  }
  return null;
}

export function firstCandidate(pending: Pending): string {
  const content = pending.content;
  if (content && typeof content === "object" && "candidates" in content) {
    const candidates = (content as { candidates?: unknown }).candidates;
    if (Array.isArray(candidates)) return candidateName(candidates[0]) ?? "";
  }
  return "";
}

export function candidates(pending: Pending): string[] {
  const content = pending.content;
  if (content && typeof content === "object" && "candidates" in content) {
    const value = (content as { candidates?: unknown }).candidates;
    if (Array.isArray(value)) {
      return value.map(candidateName).filter((item): item is string => item !== null);
    }
  }
  return [];
}
