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
import type { ShellView } from "../components/Rail";
import type {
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
import { appendDraft, getDraft, resetDraft } from "../lib/draft";
import { MIN_PASSWORD_LENGTH } from "../lib/password";
import { foldJournal, settlesDraft, type FoldResult, type LiveFold } from "../lib/events";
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
  // The rest of the turn is progress too: a settled message, a tool launch or
  // a warning all prove the drive moved on, so the gate card must not outlive
  // the frame that cleared it.
  "assistant",
  "tool_started",
  "warning",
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
  /** The rail destination; part of the URL so reload/back-forward work. */
  view: ShellView;
  sessions: SessionSummary[];
  sessionsTotal: number;
  /** Server-side rows consumed; distinct from `sessions.length` after dedupe. */
  sessionsOffset: number;
  sessionsLoading: boolean;
  sessionsLoadingMore: boolean;
  /** Human message when the session list request failed — never "no sessions". */
  sessionsError: string | null;
  inbox: InboxItem[];
  inboxLoading: boolean;
  inboxError: string | null;
  pilot: PilotStatus | null;
  pilotError: string | null;
  ready: { ok: boolean; detail: string } | null;
  filter: { status?: SessionStatus; q: string };
  currentId: string | null;
  current: SessionDetail | null;
  /** Human message when opening the current session failed (retry/back screen). */
  detailError: string | null;
  events: SessionEvent[];
  lastSeq: number;
  fold: FoldResult | null;
  connected: boolean;
  /** Failed reconnect attempts of the session stream; 0 while connected. */
  streamAttempt: number;
  /** The view was built before the stream dropped: it may be stale. */
  dataStale: boolean;
  loadingSession: boolean;
  tab: TabKey;
  sidebarOpen: boolean;
  sidebarWidth: number;
  paletteOpen: boolean;
  report: string | null;
  reportLoading: boolean;
  /** Set on a 500 report response; 404 and an empty body are not errors. */
  reportError: string | null;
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
  view: "sessions",
  sessions: [],
  sessionsTotal: 0,
  sessionsOffset: 0,
  sessionsLoading: false,
  sessionsLoadingMore: false,
  sessionsError: null,
  inbox: [],
  inboxLoading: false,
  inboxError: null,
  pilot: null,
  pilotError: null,
  ready: null,
  filter: { q: "" },
  currentId: null,
  current: null,
  detailError: null,
  events: [],
  lastSeq: 0,
  fold: null,
  connected: false,
  streamAttempt: 0,
  dataStale: false,
  loadingSession: false,
  tab: "transcript",
  sidebarOpen: false,
  sidebarWidth: storedNumber("loom-sidebar-w", 280, 264, 420),
  paletteOpen: false,
  report: null,
  reportLoading: false,
  reportError: null,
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

/** The signed-out transition: a 401 anywhere in the shell lands here. */
export function expireSession(): void {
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

/** Event kinds a paused graph can still emit; they keep the status as it was. */
const GATE_PRESERVING_KINDS = new Set(["pipeline_progress", "intervention", "verdict"]);

/**
 * Status implied by one live frame.
 *
 * A gate-clearing frame means the drive is running again: without this the
 * status stayed `waiting_hitl` until the next `done`, leaving the composer
 * blocked and a "waiting for a decision" chip with no card behind it.
 */
function nextStatus(
  previous: SessionStatus | undefined,
  event: SessionEvent,
  fold: FoldResult,
): SessionStatus {
  if (event.kind === "done") return doneStatus(event.payload, fold.error);
  if (event.kind === "error") return "failed";
  if (event.kind === "hitl_pending") return "waiting_hitl";
  if (GATE_PRESERVING_KINDS.has(event.kind)) return previous ?? "running";
  return "running";
}

let stopStream: (() => void) | null = null;

/**
 * Seq of the frame that settled the last streamed answer (deltas never enter
 * the fold). Chunks of one answer all carry the seq of the last durable event,
 * so the guard cannot be "strictly newer": it is "not older than the answer
 * that settled" — see the delta branch of `connect`.
 */
let settledSeq = 0;

/** Incremental fold of the open session: a live frame costs a frame, not a replay. */
let liveFold: LiveFold | null = null;

/** Terminal-close verification: a done frame is not the end of a goal session. */
let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
let reconnectAttempt = 0;

/** Authoritative status poll of the open session (spec §1.1 resync). */
const STATE_POLL_MS = 8_000;
let statePollTimer: ReturnType<typeof setTimeout> | null = null;
let statePollSession: string | null = null;

function stopReconnect(): void {
  if (reconnectTimer !== null) clearTimeout(reconnectTimer);
  reconnectTimer = null;
}

function scheduleReconnect(sessionId: string, isCurrent: () => boolean): void {
  if (reconnectTimer !== null) return;
  reconnectAttempt += 1;
  const delay = Math.min(10_000, 500 * 2 ** Math.min(reconnectAttempt - 1, 5));
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    if (!isCurrent()) return;
    actions.connect(sessionId);
  }, delay);
}

function stopStatePoll(): void {
  if (statePollTimer !== null) clearTimeout(statePollTimer);
  statePollTimer = null;
  statePollSession = null;
}

/** Re-check the server's status while the session is on screen, not per frame. */
function scheduleStatePoll(sessionId: string): void {
  stopStatePoll();
  statePollSession = sessionId;
  const tick = (): void => {
    statePollTimer = null;
    if (statePollSession !== sessionId || getState().currentId !== sessionId) return;
    void actions.refreshState().finally(() => {
      if (statePollSession === sessionId && getState().currentId === sessionId) {
        statePollTimer = setTimeout(tick, STATE_POLL_MS);
      }
    });
  };
  statePollTimer = setTimeout(tick, STATE_POLL_MS);
}

/** Whether two gate snapshots name the same decision. */
function samePending(left: Pending | null, right: Pending | null): boolean {
  if (left === right) return true;
  if (!left || !right) return false;
  return left.type === right.type && (left.created_at ?? null) === (right.created_at ?? null);
}

/**
 * Inbox request state.
 *
 * One fetch at a time (a burst of global frames must not pile requests up), and
 * an epoch that invalidates a response started before an optimistic dismiss or
 * clear — otherwise the older answer puts the dismissed row back on screen.
 */
let inboxEpoch = 0;
let inboxInFlight: Promise<void> | null = null;

async function fetchInbox(epoch: number): Promise<void> {
  set({ inboxLoading: true });
  try {
    const inbox = await api.inbox();
    if (epoch === inboxEpoch) {
      set({ inbox: inbox.items, inboxLoading: false, inboxError: null });
    }
  } catch (error) {
    if (epoch === inboxEpoch) {
      set({ inboxLoading: false, inboxError: "Не удалось загрузить уведомления" });
    }
    if (error instanceof ApiError && error.status === 401) expireSession();
  } finally {
    inboxInFlight = null;
    if (epoch !== inboxEpoch) {
      // A dismiss/clear landed while this response was in flight: its rows are
      // stale, so ask once more for the authoritative list.
      void actions.refreshInbox();
    }
  }
}

function safeDecode(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

const HASH_TABS: TabKey[] = ["transcript", "report", "cost", "artifacts", "journal"];

/** A URL route: either a rail destination or an open session with a pane. */
interface Route {
  view: ShellView;
  sessionId: string | null;
  tab: TabKey;
}

function parseHash(): Route {
  const hash = window.location.hash;
  const rail = /^#\/(inbox|batch|export|pipelines|skills|sessions)(?:[/?#]|$)/.exec(hash);
  if (rail) return { view: rail[1] as ShellView, sessionId: null, tab: "transcript" };
  const match = /^#\/s\/([^/?#]+)(?:\/([^/?#]+))?(?:\?node=[^&]+)?/.exec(hash);
  if (!match) return { view: "sessions", sessionId: null, tab: "transcript" };
  const raw = match[2];
  // A legacy tab (a removed research pane, `graph`) opens the transcript
  // instead of dropping the deep link to the session.
  const tab = HASH_TABS.find((item) => item === raw) ?? "transcript";
  return { view: "sessions", sessionId: safeDecode(match[1] ?? ""), tab };
}

function routeHash(route: Route): string {
  if (route.view !== "sessions") return `#/${route.view}`;
  return route.sessionId ? `#/s/${encodeURIComponent(route.sessionId)}/${route.tab}` : "";
}

/**
 * A user action adds a history entry; boot, popstate and hashchange only
 * restore one. The fallback keeps the store usable in environments (tests,
 * older browsers) where `pushState` is absent.
 */
function writeRoute(route: Route, push = false): void {
  const next = routeHash(route);
  if (window.location.hash === next) return;
  const target = next || window.location.pathname;
  const history = window.history;
  if (push && typeof history.pushState === "function") {
    history.pushState(null, "", target);
  } else {
    history.replaceState(null, "", target);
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
  const { view, sessionId, tab } = parseHash();
  if (sessionId) await actions.openSession(sessionId, { tab, push: false });
  else set({ view, tab });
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
    // Back/forward and pasted links both change the hash; popstate covers
    // history traversal where a route keeps the same fragment length.
    const applyRoute = (): void => {
      // A pasted launch link reloads nothing, so the token arrives as a hash
      // change; exchange it before treating the rest as a route.
      const bootstrap = takeBootstrapToken();
      if (bootstrap) {
        void actions.loginWithToken(bootstrap);
        return;
      }
      const { view, sessionId, tab } = parseHash();
      const current = getState();
      if (view !== current.view) set({ view });
      if (sessionId) {
        if (sessionId !== current.currentId) {
          void actions.openSession(sessionId, { tab, push: false });
          return;
        }
        if (tab !== current.tab) void actions.setTab(tab, { write: false });
      } else if (view === "sessions" && tab !== current.tab) {
        void actions.setTab(tab, { write: false });
      }
    };
    window.addEventListener("hashchange", applyRoute);
    window.addEventListener("popstate", applyRoute);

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
      const { view, sessionId, tab } = parseHash();
      if (sessionId) await actions.openSession(sessionId, { tab, push: false });
      else set({ view, tab });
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
    stopStatePoll();
    stopReconnect();
    liveFold = null;
    reconnectAttempt = 0;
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
    writeRoute({ view: "sessions", sessionId: null, tab: "transcript" });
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
        sessionsError: null,
      });
    } catch (error) {
      if (generation !== listGeneration) return;
      if (error instanceof ApiError && error.status === 401) {
        expireSession();
      } else {
        set({ sessionsError: "Не удалось загрузить анализы" });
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
    stopStatePoll();
    stopReconnect();
    liveFold = null;
    reconnectAttempt = 0;
    resetDraft();
    settledSeq = 0;
    writeRoute({ view: "sessions", sessionId: null, tab: "transcript" });
    set({
      view: "sessions",
      currentId: null,
      current: null,
      detailError: null,
      reportError: null,
      events: [],
      lastSeq: 0,
      fold: null,
      connected: false,
      streamAttempt: 0,
      dataStale: false,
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

  /** Rail destination: a URL-worthy state, unlike the old local `useState`. */
  navigateView(view: ShellView): void {
    const { currentId, tab } = getState();
    set({ view, sidebarOpen: false });
    writeRoute({ view, sessionId: view === "sessions" ? currentId : null, tab }, true);
  },

  /** Restart the session stream after an operator-visible connection drop. */
  retryConnection(): void {
    const sessionId = getState().currentId;
    if (!sessionId) return;
    set({ streamAttempt: 0, dataStale: false });
    actions.connect(sessionId);
  },

  async openSession(
    sessionId: string,
    options: { tab?: TabKey; push?: boolean } = {},
  ): Promise<void> {
    const generation = ++openGeneration;
    // Any await below may outlive the click that started it; every commit
    // checks that this session is still the one on screen.
    const stale = (): boolean =>
      generation !== openGeneration || getState().currentId !== sessionId;
    stopStream?.();
    stopStream = null;
    stopStatePoll();
    stopReconnect();
    liveFold = null;
    reconnectAttempt = 0;
    resetDraft();
    settledSeq = 0;
    const tab = options.tab ?? getState().tab;
    writeRoute({ view: "sessions", sessionId, tab }, options.push ?? true);
    set({
      view: "sessions",
      sidebarOpen: false,
      currentId: sessionId,
      current: null,
      detailError: null,
      reportError: null,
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
      streamAttempt: 0,
      dataStale: false,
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
      // The detail snapshot is only authoritative about the gate when it is at
      // least as new as the journal: opening fetches the detail first, so a
      // gate journaled in between must not be demoted by it.
      liveFold = foldJournal(events, detail.pending, detail.last_seq);
      const fold = liveFold.fold;
      const tab = getState().tab;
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
      // reload during streaming does not lose the text already sent. The guard
      // starts disarmed: an answer that is already in flight has no draft yet
      // on this connection, and its first chunk has to open one.
      if (fold.answerDraft) appendDraft(fold.answerDraft);
      // Goal bar and checklist ride along with the session snapshot.
      await Promise.all([actions.refreshGoal(), actions.refreshTodos()]);
      if (stale()) return;
      // A done row is not the end of the story: a goal round or a background
      // wake revives the session. Reconcile against the cheap state endpoint
      // before deciding that there is nothing left to follow.
      if (isTerminal(detail.session.status) && getState().goal?.phase !== "active") {
        await actions.refreshState();
      }
      if (stale()) return;
      scheduleStatePoll(sessionId);
      const status = getState().current?.session.status ?? detail.session.status;
      const alive = !isTerminal(status) || getState().goal?.phase === "active";
      // After a truncated replay the stream still has to run: it delivers the
      // skipped tail (and, for a terminal session, the final verdict/done).
      if (truncated || alive) actions.connect(sessionId);
      if (tab === "report" && detail.session.has_report) void actions.loadReport();
    } catch (error) {
      if (stale()) return;
      set({ loadingSession: false, dataStale: true });
      if (error instanceof ApiError && error.status === 401) {
        expireSession();
      } else if (error instanceof ApiError && error.status === 404) {
        // An unknown id must not leave a broken deep link behind.
        writeRoute({ view: "sessions", sessionId: null, tab: "transcript" });
        set({ detailError: "Сессия не найдена" });
      } else {
        // The error screen is the feedback; never show a draft session.
        set({ detailError: "Не удалось загрузить сессию" });
      }
    }
  },

  connect(sessionId: string): void {
    const generation = openGeneration;
    // A stream is tied to the session that opened it: late frames and late
    // closes from a previous session must not touch the current state.
    const isCurrent = (): boolean =>
      generation === openGeneration && getState().currentId === sessionId;
    stopReconnect();
    stopStream?.();
    stopStream = streamSession(sessionId, getState().lastSeq, {
      onOpen: () => {
        if (isCurrent()) set({ connected: true, streamAttempt: 0, dataStale: false });
      },
      onReconnect: (attempt) => {
        if (isCurrent()) set({ connected: false, streamAttempt: attempt, dataStale: true });
      },
      // The bus token changed: the server restarted. The journal survived, the
      // snapshot this view was built from may not have (artifacts, cost, the
      // open gate), so it is refetched instead of trusted.
      onEpochChange: () => {
        if (!isCurrent()) return;
        void actions.refreshDetail();
        void actions.refreshState();
      },
      // One store update per read: a burst of frames used to re-fold and
      // re-render once per frame, which is what made a long journal lag.
      onEvents: (batch) => {
        if (!isCurrent()) return;
        let lastSeq = getState().lastSeq;
        const incoming: SessionEvent[] = [];
        let gap = false;
        for (const event of batch) {
          // A synthetic frame announcing that the store no longer holds the
          // events right after the cursor. It carries the client's own cursor
          // as its seq, so the dedupe below would drop it silently: catch it
          // here, refetch the snapshot and say so (a gap in an audit trail is
          // never silent).
          if (event.kind === "replay_gap") {
            gap = true;
            continue;
          }
          // Streamed answer chunks never enter the journal fold: they go to the
          // draft store, which repaints once per frame and re-renders only the
          // streaming block. Re-folding per token was the lag.
          if (event.kind === "answer_delta") {
            const delta = (event.payload as { text_delta?: unknown }).text_delta;
            // Every chunk of one answer carries the seq of the last durable
            // event, so "strictly newer than the last chunk" would drop all but
            // the first and freeze the text. The stream is ordered: a chunk is
            // accepted unless its answer has already settled — then its seq did
            // not advance since the settle, which is what makes a late tail a
            // ghost and never a new answer. A chunk past a settle opens the
            // next draft (a fresh answer, live or joined mid-flight).
            if (typeof delta === "string" && delta && event.seq > settledSeq) {
              appendDraft(delta);
            }
            continue;
          }
          // The rest of the turn (commentary, tool calls) leaves the draft
          // alone: only a settled answer clears it. Only a settle that actually
          // closed a streamed answer arms the guard: the `done` right after it,
          // or a settle with no draft, must not silence the next answer, whose
          // first chunks still carry the same durable seq.
          if (settlesDraft(event)) {
            if (getDraft()) settledSeq = event.seq;
            resetDraft();
          }
          if (event.seq <= lastSeq) continue;
          lastSeq = event.seq;
          incoming.push(event);
        }
        if (gap) {
          toast("Часть журнала больше недоступна — экран перечитан с сервера", "info");
          void actions.refreshDetail();
        }
        if (incoming.length === 0) return;
        const previous = getState();
        // The fold owns the live gate: the detail snapshot is only a seed at
        // open time. Reusing `current.pending` here would pin the UI to the
        // gate state from the moment the session was opened.
        // Keep a resolved gate suppressed for ordinary events, but let a new
        // `hitl_pending` frame build the next gate from scratch. A gate that
        // is still open produces no further graph frames, so any progress
        // frame is proof that it was resolved elsewhere (another tab, CLI).
        // The seed is advanced per event so a batch keeps the same decisions
        // the per-frame path made.
        let seed = previous.fold?.pending;
        for (const event of incoming) seed = nextPendingSeed(seed, event.kind);
        let fold: FoldResult;
        if (liveFold) {
          fold = liveFold.append(incoming, seed);
        } else {
          const replay = [...previous.events, ...incoming];
          liveFold = foldJournal(replay, seed);
          fold = liveFold.fold;
        }
        // The journal is unbounded on the server: keep the live window bounded
        // so a long run cannot grow the tab forever.
        const events = [...previous.events, ...incoming].slice(-MAX_LIVE_EVENTS);
        // A new step means the drive passed a boundary: the steer queue drained
        // before that model call, so nothing is waiting anymore. A finished
        // background job (`action: "job_done"`) is not a step boundary (M5) —
        // no model call happened, so the queue keeps counting.
        const stepBoundary = incoming.some(
          (event) =>
            event.kind === "agent_step" &&
            (event.payload as { action?: unknown }).action !== "job_done",
        );
        const steerQueued = stepBoundary ? 0 : previous.steerQueued;
        let status = previous.current?.session.status ?? "running";
        for (const event of incoming) status = nextStatus(status, event, fold);
        const current = previous.current
          ? { ...previous.current, session: { ...previous.current.session, status } }
          : null;
        reconnectAttempt = 0;
        set({
          events,
          fold,
          lastSeq,
          current,
          connected: true,
          streamAttempt: 0,
          dataStale: false,
          steerQueued,
        });
      },
      onClose: (reason) => {
        if (!isCurrent()) return;
        set({ connected: false, dataStale: true });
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
        if (reason === "stopped") return;
        // A terminal close is a claim, not a fact: the session may have been
        // revived by a goal round or a background wake after the state check.
        // Reconcile once and keep following while it is alive.
        void actions.refreshState().then(() => {
          if (!isCurrent()) return;
          const alive =
            !isTerminal(getState().current?.session.status) || getState().goal?.phase === "active";
          if (alive) scheduleReconnect(sessionId, isCurrent);
        });
      },
    });
  },

  /**
   * Authoritative resync of the open session: status and gate, without
   * replaying the journal. The cheap `/state` poll keeps a stale status (or a
   * gate resolved in another tab) from sticking between frames.
   */
  async refreshState(): Promise<void> {
    const sessionId = getState().currentId;
    if (!sessionId) return;
    const generation = openGeneration;
    try {
      const snapshot = await api.state(sessionId);
      // An older server (or a stub) without the field is not authoritative.
      if (typeof snapshot.status !== "string") return;
      if (generation !== openGeneration || getState().currentId !== sessionId) return;
      const previous = getState();
      const gateChanged = !samePending(previous.current?.pending ?? null, snapshot.pending ?? null);
      set((state) =>
        state.current
          ? {
              current: {
                ...state.current,
                session: { ...state.current.session, status: snapshot.status },
              },
            }
          : {},
      );
      if (gateChanged) await actions.refreshDetail();
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) expireSession();
      // The poll is a reconciliation step; the stream stays usable.
    }
  },

  async refreshDetail(): Promise<void> {
    const sessionId = getState().currentId;
    if (!sessionId) return;
    const generation = openGeneration;
    try {
      const detail = await api.session(sessionId);
      if (generation !== openGeneration || getState().currentId !== sessionId) return;
      const events = getState().events;
      // Rebuild the incremental fold from the same window the view uses: the
      // snapshot gate is authoritative only if it is at least as new as the
      // journal (a detail fetched first must not demote a live gate).
      liveFold = foldJournal(events, detail.pending, detail.last_seq);
      set({
        current: detail,
        artifacts: detail.artifacts,
        cost: detail.cost,
        // Reconcile the gate: a cancel/approve that happened elsewhere must
        // remove it even when the journal replay is truncated.
        fold: liveFold.fold,
      });
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        expireSession();
        return;
      }
      // The detail refresh is a reconciliation step; the stream stays usable.
    }
  },

  async setTab(tab: TabKey, options: { write?: boolean; push?: boolean } = {}): Promise<void> {
    const sessionId = getState().currentId;
    // A tab only exists inside an open session. A palette command or a stale
    // deep link must not flip the rail destination without a session to show.
    if (!sessionId) return;
    const generation = openGeneration;
    // A session pane implies the sessions view, even from a palette command
    // issued while the rail shows another destination.
    set({ tab, view: "sessions" });
    // A history restore already has the right URL; writing it again would add
    // an entry and break the back button.
    if (options.write !== false && sessionId) {
      writeRoute({ view: "sessions", sessionId, tab }, options.push ?? true);
    }
    if (tab === "report" && !getState().report) {
      // Only ask the server when a report can exist: a conversation has none,
      // and a 404 per click surfaces as a console error for no reason.
      const current = getState().current;
      if (current?.session.has_report) await actions.loadReport();
    }
    if (tab === "cost" && !getState().cost && sessionId) {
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
    set({ reportLoading: true, reportError: null });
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
        // Not generated yet — not a failure. An empty body is a different state.
        set({ report: null });
      } else {
        set({ report: null, reportError: "Не удалось загрузить отчёт" });
      }
    } finally {
      if (!stale()) set({ reportLoading: false });
    }
  },

  async sendTask(input: {
    taskText?: string;
    analysisYaml?: string;
    mode?: RunMode;
    /** HITL toggle of the new session (spec §3.2); written with the hitl route. */
    hitlProfile?: HitlProfile;
    dataDir?: string;
  }): Promise<string | null> {
    let created: { session_id: string } | null = null;
    try {
      created = await api.createSession({
        task_text: input.taskText,
        analysis_yaml: input.analysisYaml,
        mode: input.mode,
        data_dir: input.dataDir,
      });
      if (input.hitlProfile === "manual") {
        await api.setHitl(created.session_id, "manual");
      }
      await api.submitTask(created.session_id, {
        task_text: input.taskText,
        analysis_yaml: input.analysisYaml,
        mode: input.mode,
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
      set({ pilot, pilotError: null });
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) expireSession();
      else set({ pilotError: "Не удалось прочитать каталоги" });
    }
  },

  async refreshInbox(): Promise<void> {
    if (inboxInFlight) return inboxInFlight;
    const run = fetchInbox(inboxEpoch);
    inboxInFlight = run;
    return run;
  },

  async dismissNotification(id: number): Promise<void> {
    // Optimistic: a notice is a fact, and the row disappearing is the feedback.
    set((previous) => ({
      inbox: previous.inbox.filter((item) => item.notification_id !== id),
    }));
    // Invalidate any inbox response that started before the row was removed.
    inboxEpoch += 1;
    try {
      await api.dismissNotification(id);
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) expireSession();
      // The POST failed: the row still exists, so restore it from the server.
      inboxEpoch += 1;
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
    // Same guard as dismiss: an older inbox answer must not undo the clear.
    inboxEpoch += 1;
    try {
      await api.clearNotifications(sessionId);
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) expireSession();
      inboxEpoch += 1;
      void actions.refreshInbox();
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
