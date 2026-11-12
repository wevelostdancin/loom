import type { CSSProperties } from "react";
import { useEffect, useMemo, useRef, useState } from "react";

import { api } from "./api/client";
import type { AgentMode, HitlProfile, TopicSummary } from "./api/types";
import type { Command } from "./components/CommandPalette";
import { CommandPalette } from "./components/CommandPalette";
import { Composer, type ComposerInput } from "./components/Composer";
import { ConfirmDialog } from "./components/ConfirmDialog";
import { Header, tabLabel } from "./components/Header";
import { InspectorPanel } from "./components/InspectorPanel";
import { Icon } from "./components/Icons";
import { MobileNav } from "./components/MobileNav";
import { Rail, type ShellView } from "./components/Rail";
import { SettingsDialog } from "./components/SettingsDialog";
import { ShortcutsDialog } from "./components/ShortcutsDialog";
import { Sidebar } from "./components/Sidebar";
import { Toasts } from "./components/Toasts";
import { Transcript } from "./components/Transcript";
import { ChainBar } from "./components/transcript/ChainBar";
import { SessionTimeline } from "./components/transcript/SessionTimeline";
import { activeNode, foldEvents } from "./lib/events";
import { STATUS_LABEL, taskTitle } from "./lib/format";
import { isExploreSession } from "./lib/mode";
import { streamGlobal } from "./lib/sse";
import { useHotkeys } from "./lib/useHotkeys";
import { useMediaQuery } from "./lib/useMediaQuery";
import { useResizable } from "./lib/useResizable";
import { WELCOME_SUB, WELCOME_TITLE } from "./lib/welcome";
import { actions, authMode, shellUnlocked, useAppState } from "./store/appStore";
import { ArtifactsPanel } from "./views/ArtifactsPanel";
import { BatchView } from "./views/BatchView";
import { CostView } from "./views/CostView";
import { ExploreHome, type ExploreStart } from "./views/ExploreHome";
import { ExploreSessionPanel } from "./views/ExploreSessionPanel";
import { ExportView } from "./views/ExportView";
import { InboxView } from "./views/InboxView";
import { LoginView } from "./views/LoginView";
import { PipelinesView } from "./views/PipelinesView";
import { ReportView } from "./views/ReportView";
import { SetupView } from "./views/SetupView";
import { SkillsView } from "./views/SkillsView";

type Theme = "dark" | "light";

const VIEW_TITLE: Record<ShellView, string> = {
  sessions: "Loom",
  explore: "Loom Explore",
  inbox: "Ждут меня",
  batch: "Партии",
  export: "Экспорт",
  pipelines: "Пайплайны",
  skills: "Скиллы",
};

function useTheme(): [Theme, (theme: Theme) => void] {
  const [theme, setTheme] = useState<Theme>(() => {
    try {
      return localStorage.getItem("loom-theme") === "dark" ? "dark" : "light";
    } catch {
      return "light";
    }
  });
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    try {
      localStorage.setItem("loom-theme", theme);
    } catch {
      // Private mode / blocked storage: the theme still applies for this tab.
    }
  }, [theme]);
  return [theme, setTheme];
}

function Welcome({
  onSend,
  busy,
  seed,
  seedKey,
  ready,
  dataRoots,
  hitlProfile,
  onHitl,
  onExplore,
}: {
  /** Sends the input; resolves to an inline error message (or null on success). */
  onSend: (input: ComposerInput) => Promise<string | null>;
  busy: boolean;
  seed: string;
  seedKey: number;
  ready: { ok: boolean; detail: string } | null;
  dataRoots: number;
  hitlProfile: HitlProfile;
  onHitl: (profile: HitlProfile) => void;
  /** Opens the Explore home: the research ecosystem has its own start screen. */
  onExplore: () => void;
}) {
  // The composer is the entry point: typing works with zero extra clicks
  // (spec §3.1). The mode is a segment in the composer bar; Auto/Explore stay
  // as quick presets, and the Explore preset opens the research home.
  const [agentMode, setAgentMode] = useState<AgentMode>("auto");
  const [topics, setTopics] = useState<TopicSummary[]>([]);
  const [topicId, setTopicId] = useState<string | null>(null);
  // A ready system without data roots is a warning, not a green light: the dot
  // must say what the sentence says (ui-brief §5: colour never lies alone).
  const readyTone = ready?.ok && dataRoots > 0 ? "run" : "wait";

  useEffect(() => {
    let cancelled = false;
    void api
      .topics()
      .then((response) => {
        if (!cancelled) setTopics(response.topics ?? []);
      })
      .catch(() => {
        // A failed topic list costs the select, not the composer: "Без темы"
        // still starts an Explore session that keeps its own corpus.
        if (!cancelled) setTopics([]);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  return (
    <div className="content welcome">
      <div className="welcome-brand">loom</div>
      <div className="welcome-head">
        <h1 className="welcome-title">{WELCOME_TITLE}</h1>
        <p className="welcome-sub">{WELCOME_SUB}</p>
      </div>
      <Composer
        key={seedKey}
        onSend={onSend}
        busy={busy}
        initialValue={seed}
        autoFocus={Boolean(seed)}
        hitlProfile={agentMode === "auto" ? hitlProfile : null}
        onHitl={agentMode === "auto" ? onHitl : undefined}
        agentMode={agentMode}
        onAgentMode={(mode) => {
          setAgentMode(mode);
          if (mode === "auto") setTopicId(null);
        }}
        topics={topics}
        topicId={topicId}
        onTopicId={setTopicId}
      />
      {/* The rail keeps the Explore section; this link is the one discoverable
          way there from the start screen. The mode switch itself lives in the
          composer bar, so there is exactly one control for it. */}
      <button type="button" className="welcome-explore-link" onClick={onExplore}>
        Перейти в исследовательский режим Loom Explore →
      </button>
      <div className="welcome-status" aria-live="polite">
        <span className="status-dot" data-tone={readyTone} aria-hidden="true" />
        {ready?.ok
          ? dataRoots > 0
            ? "Система готова: можно начинать"
            : "Система готова, но каталоги данных не заданы"
          : "Проверяю систему — LLM и Nextflow ещё не отвечают"}
        {ready?.ok && dataRoots > 0 ? (
          <span className="welcome-status-more">данные и демо доступны</span>
        ) : null}
      </div>
      <div className="welcome-foot">
        <button
          type="button"
          className="btn btn-ghost btn-sm"
          onClick={() => document.getElementById("session-search")?.focus()}
        >
          <Icon name="search" size={14} /> Найти прошлый анализ
        </button>
        <span className="welcome-hint">
          <kbd className="kbd">⌘</kbd>
          <kbd className="kbd">K</kbd> — все команды
        </span>
      </div>
    </div>
  );
}

export function App() {
  const state = useAppState();
  const [theme, setTheme] = useTheme();
  const [view, setView] = useState<ShellView>("sessions");
  const [settings, setSettings] = useState(false);
  const [shortcuts, setShortcuts] = useState(false);
  const [sending, setSending] = useState(false);
  const [answering, setAnswering] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [stopError, setStopError] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  // HITL toggle of the next Auto session (spec §3.2); a session keeps its fact.
  const [hitlProfile, setHitlProfile] = useState<HitlProfile>("smart");
  const [seed, setSeed] = useState("");
  const [seedKey, setSeedKey] = useState(0);
  const [announcement, setAnnouncement] = useState("");
  const [confirmStop, setConfirmStop] = useState(false);
  // Filled by Transcript while the log is mounted; the header chip calls it.
  const transcriptJump = useRef<(() => void) | null>(null);

  const overlay = useMediaQuery("(max-width: 1099.98px)");
  const mobile = useMediaQuery("(max-width: 719.98px)");

  useEffect(() => {
    void actions.boot();
  }, []);

  // The shell's background work runs behind a session and behind loopback
  // open mode; only the password card has nothing to refresh yet. Gating on
  // `authenticated` alone skipped both effects on the open-mode dev server.
  const unlocked = shellUnlocked(state.auth);

  // The HITL inbox must reflect runs that start waiting elsewhere (another
  // tab, the CLI). A cross-session stream makes the badge instant; a slow
  // poll stays as the fallback for a dropped stream or an old server that
  // does not have /events/global yet.
  useEffect(() => {
    if (!unlocked) return;
    // A burst of frames (a gate resolving across sessions) used to fire one
    // inbox request per frame; throttle to one refresh per 500 ms and let the
    // store's in-flight guard drop the duplicates.
    let timer: number | null = null;
    let last = 0;
    const refresh = (): void => {
      if (timer !== null) return;
      const wait = Math.max(0, 500 - (Date.now() - last));
      timer = window.setTimeout(() => {
        timer = null;
        last = Date.now();
        void actions.refreshInbox();
      }, wait);
    };
    const stop = streamGlobal(refresh);
    const poll = window.setInterval(() => void actions.refreshInbox(), 60_000);
    return () => {
      stop();
      window.clearInterval(poll);
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [unlocked]);

  useEffect(() => {
    return () => {
      document.body.style.overflow = "";
      document.querySelector<HTMLElement>(".main")?.removeAttribute("inert");
      document.querySelector<HTMLElement>(".rail")?.removeAttribute("inert");
      document.querySelector<HTMLElement>(".sidebar")?.removeAttribute("inert");
    };
  }, []);

  const wasOpen = useRef(false);
  useEffect(() => {
    const main = document.querySelector<HTMLElement>(".main");
    const rail = document.querySelector<HTMLElement>(".rail");
    const sidebar = document.querySelector<HTMLElement>(".sidebar");
    if (!overlay) {
      main?.removeAttribute("inert");
      rail?.removeAttribute("inert");
      sidebar?.removeAttribute("inert");
      document.body.style.overflow = "";
      wasOpen.current = state.sidebarOpen;
      return;
    }
    if (state.sidebarOpen) {
      main?.setAttribute("inert", "");
      rail?.setAttribute("inert", "");
      sidebar?.removeAttribute("inert");
      document.body.style.overflow = "hidden";
      window.setTimeout(() => document.querySelector<HTMLElement>(".sidebar-close")?.focus(), 0);
      wasOpen.current = true;
      return;
    }
    main?.removeAttribute("inert");
    rail?.removeAttribute("inert");
    sidebar?.setAttribute("inert", "");
    document.body.style.overflow = "";
    if (wasOpen.current) document.getElementById("sidebar-toggle")?.focus();
    wasOpen.current = false;
  }, [overlay, state.sidebarOpen]);

  // The drawer is modal on small screens: inert alone stops pointer/AT access
  // to the page, but Tab must still cycle inside the panel.
  useEffect(() => {
    if (!overlay || !state.sidebarOpen) return;
    const sidebar = document.querySelector<HTMLElement>(".sidebar");
    if (!sidebar) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Tab" || event.isComposing) return;
      const items = Array.from(
        sidebar.querySelectorAll<HTMLElement>(
          'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
        ),
      ).filter((element) => element.offsetParent !== null);
      const first = items[0];
      const last = items[items.length - 1];
      if (!first || !last) return;
      const active = document.activeElement as HTMLElement | null;
      const inside = active ? sidebar.contains(active) : false;
      if (!inside) {
        event.preventDefault();
        first.focus();
      } else if (event.shiftKey && active === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && active === last) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [overlay, state.sidebarOpen]);

  const fold = useMemo(
    () => state.fold ?? foldEvents(state.events, state.current?.pending, state.current?.last_seq),
    [state.fold, state.events, state.current?.pending, state.current?.last_seq],
  );

  // The mission strip's live phase phrase: stage + plan step count.
  const phase = useMemo(() => {
    const node = activeNode(fold.graph);
    if (!node) return null;
    const chain = fold.chain;
    const count =
      chain && chain.completed != null && chain.total
        ? ` · шаг ${chain.completed}/${chain.total}`
        : "";
    return `${node.label}${count}`;
  }, [fold]);

  const current = state.current;
  const status = current?.session.status ?? null;
  const explore = isExploreSession(current?.session);

  // The open session's fact wins; the local toggle only seeds the next one.
  // An Explore session runs its own `free` profile, so it has no toggle.
  const activeHitl: HitlProfile | null = explore
    ? null
    : (current?.session.hitl_profile ?? hitlProfile);

  const changeHitl = (profile: HitlProfile) => {
    setHitlProfile(profile);
    if (state.currentId) void actions.setHitlProfile(profile);
  };

  // The Explore home starts research sessions: same store path, ecosystem mode.
  const startExplore = async (input: ExploreStart): Promise<string | null> => {
    const error = await actions.sendTask({
      taskText: input.taskText,
      dataDir: input.dataDir,
      topicId: input.topicId,
      agentMode: "explore",
    });
    if (!error) setView("sessions");
    return error;
  };

  const resizer = useResizable({
    value: state.sidebarWidth,
    min: 264,
    max: 420,
    onChange: (width) => actions.setSidebarWidth(width),
  });

  const navigate = (next: ShellView) => {
    setView(next);
    actions.toggleSidebar(false);
  };

  const send = async (input: ComposerInput): Promise<string | null> => {
    setSending(true);
    try {
      // A finished agent session is a conversation: a new message is the next
      // turn of the same transcript, not a fresh session. Picking a data folder
      // still means "new analysis" and creates a session.
      const terminal = ["done", "failed", "refused", "cancelled"].includes(status ?? "");
      const canContinue = Boolean(
        state.currentId && terminal && input.taskText?.trim() && !input.dataDir,
      );
      const error =
        canContinue && state.currentId
          ? await actions.continueSession(state.currentId, input.taskText?.trim() ?? "")
          : await actions.sendTask(input);
      if (!error) {
        setSeed("");
        setView("sessions");
      }
      return error;
    } finally {
      setSending(false);
    }
  };

  const answer = async (
    decision: "approve" | "reject",
    options: { comment?: string; choice?: string; content?: Record<string, unknown> },
  ) => {
    setAnswering(true);
    try {
      await actions.answerPending(decision, options);
    } finally {
      setAnswering(false);
    }
  };

  const stop = async () => {
    setStopping(true);
    try {
      // The failure is shown next to the stop button, at the point of action.
      setStopError(await actions.stopSession());
    } finally {
      setStopping(false);
    }
  };

  // The header button used to fire both refreshes with no visible change: a
  // stale screen and a fresh one looked identical. The spin is the receipt.
  const refresh = async () => {
    setRefreshing(true);
    try {
      await Promise.all([actions.refreshDetail(), actions.refreshSessions()]);
    } finally {
      setRefreshing(false);
    }
  };

  const openSettings = () => setSettings(true);
  const openShortcuts = () => setShortcuts(true);

  const commands = useMemo<Command[]>(() => {
    const list: Command[] = [
      {
        id: "new",
        group: "Действия",
        label: "Новый анализ",
        icon: "plus",
        run: () => {
          navigate("sessions");
          actions.resetSession();
          setSeed("");
          setSeedKey((key) => key + 1);
        },
      },
      {
        id: "search",
        group: "Действия",
        label: "Найти анализ",
        icon: "search",
        hint: "/",
        run: () => {
          navigate("sessions");
          actions.toggleSidebar(true);
          window.setTimeout(() => document.getElementById("session-search")?.focus(), 60);
        },
      },
      {
        id: "sessions",
        group: "Перейти",
        label: "Анализы",
        icon: "sessions",
        hint: "G S",
        run: () => navigate("sessions"),
      },
      {
        id: "inbox",
        group: "Перейти",
        label: "Ждут меня",
        icon: "inbox",
        hint: "G I",
        run: () => {
          navigate("inbox");
          void actions.refreshInbox();
        },
      },
      {
        id: "batch",
        group: "Перейти",
        label: "Партии",
        icon: "batch",
        hint: "G B",
        run: () => navigate("batch"),
      },
      {
        id: "export",
        group: "Перейти",
        label: "Экспорт",
        icon: "download",
        hint: "G E",
        run: () => navigate("export"),
      },
      {
        id: "pipelines",
        group: "Перейти",
        label: "Пайплайны",
        icon: "pipelines",
        hint: "G P",
        run: () => navigate("pipelines"),
      },
      {
        id: "skills",
        group: "Перейти",
        label: "Скиллы",
        icon: "list",
        hint: "G K",
        run: () => navigate("skills"),
      },
      {
        id: "report",
        group: "Сессия",
        label: "Отчёт",
        icon: "report",
        run: () => {
          setView("sessions");
          void actions.setTab("report");
        },
      },
      {
        id: "cost",
        group: "Сессия",
        label: "Токены",
        icon: "cost",
        run: () => {
          setView("sessions");
          void actions.setTab("cost");
        },
      },
      {
        id: "theme",
        group: "Настройки",
        label: theme === "dark" ? "Светлая тема" : "Тёмная тема",
        icon: theme === "dark" ? "sun" : "moon",
        run: () => setTheme(theme === "dark" ? "light" : "dark"),
      },
      {
        id: "settings",
        group: "Настройки",
        label: "Настройки",
        icon: "settings",
        run: openSettings,
      },
      {
        id: "shortcuts",
        group: "Настройки",
        label: "Горячие клавиши",
        icon: "keyboard",
        hint: "?",
        run: openShortcuts,
      },
    ];
    if (status === "running" || status === "waiting_hitl" || status === "pending") {
      list.splice(2, 0, {
        id: "stop",
        group: "Действия",
        label: "Остановить запуск",
        icon: "stop",
        run: () => setConfirmStop(true),
      });
    }
    // A conversation has no report: the command would open an empty inspector
    // (and ask the server for a 404). Tokens stay — they exist for a chat too.
    // An Explore session always has its research report, so the command stays;
    // it has no cost view (spec §4.2), so its tokens command would be a dead end.
    const noReport = fold.analysis === false && !isExploreSession(state.current?.session);
    return list.filter(
      (command) => !(noReport && command.id === "report") && !(explore && command.id === "cost"),
    );
  }, [status, theme, fold.analysis, explore, navigate, stop, openSettings, openShortcuts]);

  useHotkeys(
    {
      "mod+k": () => actions.togglePalette(),
      "mod+b": () => actions.toggleSidebar(),
      "?": openShortcuts,
      esc: () => {
        if (state.paletteOpen || settings || shortcuts) return;
        if (overlay && state.sidebarOpen) actions.toggleSidebar(false);
      },
      "g s": () => navigate("sessions"),
      "g i": () => {
        navigate("inbox");
        void actions.refreshInbox();
      },
      "g b": () => navigate("batch"),
      "g p": () => navigate("pipelines"),
      "g e": () => navigate("export"),
      "g k": () => navigate("skills"),
      "/": () => {
        navigate("sessions");
        actions.toggleSidebar(true);
        window.setTimeout(() => document.getElementById("session-search")?.focus(), 60);
      },
      r: () => {
        void actions.refreshDetail();
        void actions.refreshSessions();
      },
    },
    !settings && !shortcuts && !state.paletteOpen && !confirmStop,
  );

  const title = current ? taskTitle(current.session.task_text, current.session.session_id) : null;

  useEffect(() => {
    document.title = `${view === "sessions" ? (title ?? "Loom") : VIEW_TITLE[view]} — Loom`;
  }, [title, view]);

  useEffect(() => {
    if (view !== "sessions") {
      setAnnouncement(VIEW_TITLE[view]);
      return;
    }
    const parts = [title ?? "Loom"];
    if (status) parts.push(STATUS_LABEL[status]);
    if (state.tab !== "transcript") parts.push(tabLabel(state.tab));
    setAnnouncement(parts.join(". "));
  }, [title, status, state.tab, view]);

  // A conversation has the transcript and its token usage. A deep link or a
  // previous tab that points at a report of a chat moves back to the chat
  // instead of showing an empty report. An Explore session has no run report
  // either, but its "report" pane is the research report, so it stays.
  useEffect(() => {
    // Wait for the journal: an empty fold is "unknown", not "chat". A chat
    // with a deep-linked report tab is moved back once its events arrive.
    if (
      view === "sessions" &&
      !explore &&
      fold.analysis === false &&
      state.events.length > 0 &&
      state.tab === "report"
    ) {
      void actions.setTab("transcript");
    }
  }, [explore, fold.analysis, state.events.length, state.tab, view]);

  if (!state.booted) {
    return <div className="empty">Загружаю Loom…</div>;
  }

  const mode = authMode(state.auth);
  // A fresh deployment has no account: the first card creates one instead of
  // asking for a password nobody could have set yet.
  if (mode === "setup") {
    return <SetupView onSubmit={(input) => actions.setup(input)} />;
  }
  if (mode !== "session") {
    return (
      <LoginView
        openMode={mode === "open"}
        error={state.authError}
        onSubmit={(input) => actions.login(input)}
        onContinue={() => void actions.enterOpenMode()}
      />
    );
  }

  // The composer stays mounted on every Explore pane too: the chat is the left
  // column of the research workbench, never replaced by a pane.
  const composerVisible =
    view === "sessions" && Boolean(state.currentId) && (state.tab === "transcript" || explore);

  const composer = composerVisible ? (
    // A live drive (running/paused) mounts the Composer with its flow
    // controls (spec §1.2: pause/steer/rewind while the drive is going).
    fold.pending || status === "pending" ? (
      <div className="composer-wrap">
        <div className="composer-lock">
          {fold.pending
            ? "Примите решение по точке утверждения, чтобы продолжить"
            : "Агент работает…"}
        </div>
      </div>
    ) : (
      <Composer onSend={send} busy={sending} hitlProfile={activeHitl} onHitl={changeHitl} />
    )
  ) : null;

  const body = () => {
    if (view === "inbox")
      return (
        <InboxView
          items={state.inbox}
          loading={state.inboxLoading}
          onOpen={(id) => {
            // Opening a session acknowledges every notice it produced: a
            // session can have several finished jobs, and leaving N-1 rows
            // behind is the accumulation this page exists to stop.
            void actions.clearNotifications(id);
            setView("sessions");
            void actions.openSession(id);
          }}
          onRefresh={() => void actions.refreshInbox()}
          onDismiss={(notificationId) => void actions.dismissNotification(notificationId)}
          onClearNotices={() => void actions.clearNotifications()}
          onExport={() => navigate("export")}
        />
      );
    if (view === "batch")
      return <BatchView onOpen={(id) => (id ? void actions.openSession(id) : undefined)} />;
    if (view === "export")
      return (
        <ExportView sessions={state.sessions} onRefresh={() => void actions.refreshSessions()} />
      );
    if (view === "explore")
      return (
        <ExploreHome
          onStart={startExplore}
          onOpenSession={(id) => {
            setView("sessions");
            void actions.openSession(id);
          }}
        />
      );
    if (view === "pipelines") return <PipelinesView />;
    if (view === "skills") return <SkillsView />;
    if (!state.currentId)
      return (
        <Welcome
          onSend={send}
          busy={sending}
          seed={seed}
          seedKey={seedKey}
          ready={state.ready}
          dataRoots={state.pilot?.data_roots.length ?? 0}
          hitlProfile={hitlProfile}
          onHitl={changeHitl}
          onExplore={() => navigate("explore")}
        />
      );
    if (state.loadingSession && !current) {
      return (
        <div className="content" aria-busy="true">
          <div className="skeleton skeleton-title" />
          <div className="skeleton skeleton-line" />
          <div className="skeleton skeleton-line skeleton-short" />
        </div>
      );
    }
    if (explore)
      return (
        <div className="content">
          <Transcript
            state={state}
            fold={fold}
            busy={answering}
            onApprove={(choice, content) => void answer("approve", { choice, content })}
            onReject={(comment) => void answer("reject", { comment })}
            onRetry={() => void actions.retrySession()}
            onOpenReport={() => void actions.setTab("report")}
            jumpRef={transcriptJump}
          />
        </div>
      );
    switch (state.tab) {
      case "report":
        return (
          <div className="content-wide split">
            <ReportView state={state} onReload={() => void actions.loadReport()} />
            <ArtifactsPanel sessionId={state.currentId} artifacts={state.artifacts} />
          </div>
        );
      case "cost":
        return (
          <div className="content-wide split">
            <CostView cost={state.cost} />
            <ArtifactsPanel sessionId={state.currentId} artifacts={state.artifacts} />
          </div>
        );
      default:
        return (
          <div className="content">
            <Transcript
              state={state}
              fold={fold}
              busy={answering}
              onApprove={(choice, content) => void answer("approve", { choice, content })}
              onReject={(comment) => void answer("reject", { comment })}
              onRetry={() => void actions.retrySession()}
              onOpenReport={() => void actions.setTab("report")}
              jumpRef={transcriptJump}
            />
          </div>
        );
    }
  };

  return (
    <div className="app" style={{ "--loom-sidebar-w": `${state.sidebarWidth}px` } as CSSProperties}>
      <a
        className="skip-link"
        href="#main-content"
        onClick={(event) => {
          // The fragment is also the session route: focusing must not rewrite
          // the hash and drop the deep link.
          event.preventDefault();
          document.getElementById("main-content")?.focus();
        }}
      >
        Перейти к содержимому
      </a>
      <div className="sr-only" role="status" aria-live="polite">
        {announcement}
      </div>
      <Rail
        view={view}
        onView={navigate}
        theme={theme}
        onToggleTheme={() => setTheme(theme === "dark" ? "light" : "dark")}
        live={state.connected}
        onOpenSettings={openSettings}
        inboxCount={state.inbox.filter((item) => item.notification_id == null).length}
      />
      {overlay && state.sidebarOpen ? (
        <button
          type="button"
          className="scrim"
          aria-label="Закрыть список анализов"
          onClick={() => actions.toggleSidebar(false)}
        />
      ) : null}
      <Sidebar
        onOpen={(id) => {
          setView("sessions");
          void actions.openSession(id);
        }}
        onNew={() => {
          navigate("sessions");
          actions.resetSession();
          setSeed("");
          setSeedKey((key) => key + 1);
        }}
        onFilter={(statusFilter) => actions.setStatusFilter(statusFilter)}
        onQuery={(q) => actions.setQuery(q)}
        onClose={() => actions.toggleSidebar(false)}
        onLoadMore={() => void actions.loadMoreSessions()}
        onClearFilters={() => actions.clearFilters()}
        inert={overlay && !state.sidebarOpen}
      />
      {!overlay ? (
        <button
          type="button"
          className="sidebar-resizer"
          aria-label="Ширина списка анализов"
          {...resizer}
        />
      ) : null}
      <main className="main" id="main-content" tabIndex={-1}>
        <Header
          title={view === "sessions" ? title : null}
          status={view === "sessions" ? status : null}
          sessionId={view === "sessions" ? state.currentId : null}
          updatedAt={current?.session.updated_at ?? null}
          connected={state.connected}
          tab={state.tab}
          onTab={(tab) => void actions.setTab(tab)}
          onToggleSidebar={() => actions.toggleSidebar()}
          sidebarOpen={state.sidebarOpen}
          onPalette={() => actions.togglePalette(true)}
          onRefresh={() => void refresh()}
          refreshing={refreshing}
          onStop={() => setConfirmStop(true)}
          stopping={stopping}
          stopError={stopError}
          busy={state.loadingSession}
          onJumpToNow={
            state.tab === "transcript" && state.currentId
              ? () => transcriptJump.current?.()
              : undefined
          }
          mode={current?.session.mode ?? null}
          agentMode={current?.session.agent_mode ?? null}
          analysis={fold.analysis}
          cost={state.cost}
          phase={phase}
          pending={Boolean(fold.pending)}
        />
        {view === "sessions" && fold.chain ? (
          <ChainBar
            label="План"
            meta={
              fold.chain.completed != null && fold.chain.total
                ? `${fold.chain.completed}/${fold.chain.total}`
                : ""
            }
            percent={fold.chain.percent}
          />
        ) : null}
        {view === "sessions" && state.tab === "transcript" && state.currentId ? (
          <SessionTimeline events={state.events} />
        ) : null}
        {view === "sessions" && explore && state.currentId && state.tab !== "transcript" ? (
          // Split research workbench (spec §4.2): the transcript and the
          // composer stay on the left for every research pane; the pane is the
          // right column. On narrow screens the pane stacks under the chat.
          <div className="workbench workbench-research">
            <div className="workbench-main">
              <div className="main-body">{body()}</div>
              {composer}
            </div>
            <ExploreSessionPanel state={state} tab={state.tab} />
          </div>
        ) : view === "sessions" && !explore && state.tab === "transcript" && state.currentId ? (
          <div className="workbench">
            <div className="workbench-main">
              <div className="main-body">{body()}</div>
              {composer}
            </div>
            <InspectorPanel
              state={state}
              fold={fold}
              onOpenReport={() => void actions.setTab("report")}
            />
          </div>
        ) : (
          <>
            <div className="main-body">{body()}</div>
            {composer}
          </>
        )}
      </main>
      {mobile ? <MobileNav view={view} onView={navigate} onMore={() => setSettings(true)} /> : null}
      <CommandPalette
        open={state.paletteOpen}
        onClose={() => actions.togglePalette(false)}
        commands={commands}
      />
      <ShortcutsDialog open={shortcuts} onClose={() => setShortcuts(false)} />

      {settings ? (
        <SettingsDialog
          state={state}
          theme={theme}
          onTheme={setTheme}
          onShortcuts={() => {
            setSettings(false);
            setShortcuts(true);
          }}
          onClose={() => setSettings(false)}
        />
      ) : null}
      {confirmStop ? (
        <ConfirmDialog
          title="Остановить запуск?"
          body="Текущий запуск будет отменён, незавершённые процессы остановятся. Отчёт и журнал останутся доступны."
          confirmLabel="Остановить"
          danger
          onCancel={() => setConfirmStop(false)}
          onConfirm={() => {
            setConfirmStop(false);
            void stop();
          }}
        />
      ) : null}
      <Toasts items={state.toasts} onDismiss={(id) => actions.dismissToast(id)} />
    </div>
  );
}
