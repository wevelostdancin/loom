import type { CSSProperties } from "react";
import { useEffect, useMemo, useRef, useState } from "react";

import type { Command } from "./components/CommandPalette";
import { AssistantDialog } from "./components/AssistantDialog";
import { CommandPalette } from "./components/CommandPalette";
import { Composer, type ComposerInput } from "./components/Composer";
import { ConfirmDialog } from "./components/ConfirmDialog";
import { Header } from "./components/Header";
import { InspectorDock } from "./components/InspectorDock";
import { Icon } from "./components/Icons";
import { MobileNav } from "./components/MobileNav";
import { Rail, type ShellView } from "./components/Rail";
import { SettingsDialog } from "./components/SettingsDialog";
import { ShortcutsDialog } from "./components/ShortcutsDialog";
import { Sidebar } from "./components/Sidebar";
import { StatusBar } from "./components/StatusBar";
import { Toasts } from "./components/Toasts";
import { Transcript } from "./components/Transcript";
import { foldEvents } from "./lib/events";
import { STATUS_LABEL, taskTitle } from "./lib/format";
import { useHotkeys } from "./lib/useHotkeys";
import { useMediaQuery } from "./lib/useMediaQuery";
import { useResizable } from "./lib/useResizable";
import { actions, useAppState } from "./store/appStore";
import { ArtifactsPanel } from "./views/ArtifactsPanel";
import { BatchView } from "./views/BatchView";
import { CostView } from "./views/CostView";
import { GraphView } from "./views/GraphView";
import { HistoryView } from "./views/HistoryView";
import { InboxView } from "./views/InboxView";
import { LoginView } from "./views/LoginView";
import { ObservationsView } from "./views/ObservationsView";
import { PipelinesView } from "./views/PipelinesView";
import { ReportView } from "./views/ReportView";

type Theme = "dark" | "light";

const VIEW_TITLE: Record<ShellView, string> = {
  sessions: "Loom",
  inbox: "Ждут меня",
  batch: "Партии",
  pipelines: "Пайплайны",
  history: "История",
};

const EXAMPLES = [
  "Дифференциальная экспрессия риса: 12 образцов, контраст salt_vs_control, референс ASM465v1",
  "16S-метагеномика почвы, парные риды, 3 биогруппы",
  "Проверьте выбранный ранее пайплайн и параметры запуска для образца S1",
];

function useTheme(): [Theme, (theme: Theme) => void] {
  const [theme, setTheme] = useState<Theme>(() => {
    try {
      return localStorage.getItem("loom-theme") === "light" ? "light" : "dark";
    } catch {
      return "dark";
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
  onPick,
  onDemo,
  onAssistant,
  busy,
  demoBusy,
  seed,
  seedKey,
  ready,
  dataRoots,
}: {
  onSend: (input: ComposerInput) => Promise<boolean>;
  onPick: (text: string) => void;
  onDemo: () => void;
  onAssistant: () => void;
  busy: boolean;
  demoBusy: boolean;
  seed: string;
  seedKey: number;
  ready: { ok: boolean; detail: string } | null;
  dataRoots: number;
}) {
  return (
    <div className="content welcome">
      <div className="welcome-head">
        <h1 className="welcome-title">Что проанализируем?</h1>
        <p className="welcome-sub">
          Выберите режим: авторитетное воспроизведение по analysis.yaml или исследование, где
          процесс подтверждаете вы. Loom покажет план, выполнит анализ и соберёт отчёт с RO-Crate и
          аудитом.
        </p>
      </div>
      <Composer
        key={seedKey}
        onSend={onSend}
        busy={busy}
        initialValue={seed}
        autoFocus={Boolean(seed)}
      />
      <div className="welcome-demo">
        <div>
          <div className="welcome-demo-title">Проверить платформу за 10 минут</div>
          <p className="welcome-demo-text">
            Синтетический RNA-seq: известные данные, ожидаемые результаты, verdict и RO-Crate.
            Ничего не нужно загружать.
          </p>
        </div>
        <div className="welcome-demo-actions">
          <button type="button" className="btn btn-sm" onClick={onAssistant}>
            <Icon name="list" size={14} />
            Дизайн эксперимента
          </button>
          <button
            type="button"
            className="btn btn-primary btn-sm"
            disabled={demoBusy}
            onClick={onDemo}
          >
            <Icon name="pipelines" size={14} />
            {demoBusy ? "Создаю демо…" : "Загрузить демо"}
          </button>
        </div>
      </div>
      <div className="welcome-checks" aria-label="Готовность первого запуска">
        <span data-ok="true">
          <Icon name="check" size={12} /> Стек и токен
        </span>
        <span data-ok={ready ? ready.ok : undefined} title={ready?.detail}>
          <Icon name={ready?.ok ? "check" : "alert"} size={12} />
          LLM и Nextflow{ready ? (ready.ok ? " готовы" : " не готовы — проверьте /ready") : ""}
        </span>
        <span data-ok={dataRoots > 0} title="LOOM_DATA_ROOTS">
          <Icon name={dataRoots > 0 ? "check" : "alert"} size={12} />
          Данные: {dataRoots > 0 ? `каталогов: ${dataRoots}` : "каталоги не заданы"}
        </span>
        <span data-ok="true">
          <Icon name="check" size={12} /> Демо-запуск доступен
        </span>
      </div>
      <div className="welcome-examples">
        <div className="welcome-label">Например</div>
        {EXAMPLES.map((hint) => (
          <button key={hint} type="button" className="welcome-example" onClick={() => onPick(hint)}>
            <Icon name="chevronRight" size={14} />
            <span>{hint}</span>
          </button>
        ))}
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
  const [demoBusy, setDemoBusy] = useState(false);
  const [assistantOpen, setAssistantOpen] = useState(false);
  const [answering, setAnswering] = useState(false);
  const [stopping, setStopping] = useState(false);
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

  // The HITL inbox must survive a closed tab: poll so the badge and the list
  // reflect runs that started waiting elsewhere (another tab, the CLI).
  useEffect(() => {
    if (!state.auth?.authenticated) return;
    const timer = window.setInterval(() => void actions.refreshInbox(), 20_000);
    return () => window.clearInterval(timer);
  }, [state.auth?.authenticated]);

  useEffect(() => {
    document.documentElement.dataset.density = state.density;
  }, [state.density]);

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
    () => state.fold ?? foldEvents(state.events, state.current?.pending),
    [state.fold, state.events, state.current?.pending],
  );

  const current = state.current;
  const status = current?.session.status ?? null;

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

  const send = async (input: ComposerInput): Promise<boolean> => {
    setSending(true);
    try {
      const accepted = await actions.sendTask(input);
      if (accepted) {
        setSeed("");
        setView("sessions");
      }
      return accepted;
    } finally {
      setSending(false);
    }
  };

  const startDemo = async () => {
    setDemoBusy(true);
    try {
      const accepted = await actions.startDemo();
      if (accepted) setView("sessions");
    } finally {
      setDemoBusy(false);
    }
  };

  const answer = async (
    decision: "approve" | "reject",
    options: { comment?: string; choice?: string },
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
      await actions.stopSession();
    } finally {
      setStopping(false);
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
        id: "pipelines",
        group: "Перейти",
        label: "Пайплайны",
        icon: "pipelines",
        hint: "G P",
        run: () => navigate("pipelines"),
      },
      {
        id: "history",
        group: "Перейти",
        label: "История",
        icon: "history",
        hint: "G H",
        run: () => navigate("history"),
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
        id: "graph",
        group: "Сессия",
        label: "Граф",
        icon: "graph",
        run: () => {
          setView("sessions");
          void actions.setTab("graph");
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
        id: "density",
        group: "Настройки",
        label: state.density === "comfortable" ? "Компактная плотность" : "Комфортная плотность",
        icon: "settings",
        run: () => actions.setDensity(state.density === "comfortable" ? "compact" : "comfortable"),
      },
      {
        id: "assistant",
        group: "Действия",
        label: "Ассистент: дизайн эксперимента",
        icon: "list",
        run: () => setAssistantOpen(true),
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
    return list;
  }, [status, theme, state.density, navigate, stop, openSettings, openShortcuts]);

  useHotkeys(
    {
      "mod+k": () => actions.togglePalette(),
      "mod+b": () => actions.toggleSidebar(),
      "mod+j": () => actions.toggleInspector(),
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
      "g h": () => navigate("history"),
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
  const showInspector =
    view === "sessions" &&
    state.tab === "transcript" &&
    Boolean(state.currentId) &&
    state.inspectorOpen;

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
    if (state.tab !== "transcript") {
      parts.push(
        state.tab === "graph"
          ? "Граф"
          : state.tab === "report"
            ? "Отчёт"
            : state.tab === "cost"
              ? "Токены"
              : "Наблюдения",
      );
    }
    setAnnouncement(parts.join(". "));
  }, [title, status, state.tab, view]);

  if (!state.booted) {
    return <div className="empty">Загружаю Loom…</div>;
  }

  if (!state.auth?.authenticated) {
    return (
      <LoginView
        openMode={state.auth?.open_mode ?? false}
        error={state.authError}
        onSubmit={(token) => actions.login(token)}
      />
    );
  }

  const composer =
    view === "sessions" && state.currentId && state.tab === "transcript" ? (
      fold.pending ? (
        <div className="composer-wrap">
          <div className="composer-lock">
            Примите решение по точке утверждения, чтобы продолжить
          </div>
        </div>
      ) : (
        <Composer onSend={send} busy={sending} />
      )
    ) : null;

  const body = () => {
    if (view === "inbox")
      return (
        <InboxView
          items={state.inbox}
          loading={state.inboxLoading}
          reminderHours={state.pilot?.hitl_reminder_hours ?? 2}
          timeoutHours={state.pilot?.hitl_timeout_hours ?? 24}
          onOpen={(id) => {
            setView("sessions");
            void actions.openSession(id);
          }}
          onRefresh={() => void actions.refreshInbox()}
        />
      );
    if (view === "batch")
      return <BatchView onOpen={(id) => (id ? void actions.openSession(id) : undefined)} />;
    if (view === "pipelines") return <PipelinesView />;
    if (view === "history")
      return <HistoryView state={state} onOpen={(id) => id && void actions.openSession(id)} />;
    if (!state.currentId)
      return (
        <Welcome
          onSend={send}
          onPick={(text) => {
            setSeed(text);
            setSeedKey((key) => key + 1);
          }}
          onDemo={() => void startDemo()}
          onAssistant={() => setAssistantOpen(true)}
          busy={sending}
          demoBusy={demoBusy}
          seed={seed}
          seedKey={seedKey}
          ready={state.ready}
          dataRoots={state.pilot?.data_roots.length ?? 0}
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
    switch (state.tab) {
      case "graph":
        return (
          <div className="content-wide graph-page">
            <GraphView
              fold={fold}
              status={status}
              nodeId={state.graphNode}
              onNodeChange={(node) => actions.setGraphNode(node)}
            />
          </div>
        );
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
      case "observations":
        return (
          <div className="content-wide">
            <ObservationsView sessionId={state.currentId} refreshKey={state.events.length} />
          </div>
        );
      default:
        return (
          <div className="content">
            <Transcript
              state={state}
              fold={fold}
              busy={answering}
              onApprove={(choice) => void answer("approve", { choice })}
              onReject={(comment) => void answer("reject", { comment })}
              onOpenGraph={(node) => {
                void actions.setTab("graph");
                actions.setGraphNode(node);
              }}
              onRetry={() => void actions.retrySession()}
              onOpenReport={() => void actions.setTab("report")}
              jumpRef={transcriptJump}
            />
          </div>
        );
    }
  };

  return (
    <div
      className="app"
      data-inspector={showInspector ? "true" : undefined}
      style={{ "--loom-sidebar-w": `${state.sidebarWidth}px` } as CSSProperties}
    >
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
        inboxCount={state.inbox.length}
        overdueCount={state.inbox.filter((item) => item.escalation === "overdue").length}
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
        state={state}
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
          onInspector={() => actions.toggleInspector()}
          inspectorOpen={state.inspectorOpen}
          onRefresh={() => {
            void actions.refreshDetail();
            void actions.refreshSessions();
          }}
          onStop={() => setConfirmStop(true)}
          stopping={stopping}
          busy={state.loadingSession}
          onJumpToNow={
            state.tab === "transcript" && state.currentId
              ? () => transcriptJump.current?.()
              : undefined
          }
          mode={current?.session.mode ?? null}
        />
        <div
          className={`main-body${
            view === "sessions" && state.tab === "graph" && state.currentId ? " is-graph" : ""
          }`}
        >
          {body()}
        </div>
        {showInspector ? (
          <InspectorDock
            fold={fold}
            onClose={() => actions.toggleInspector(false)}
            onOpenGraph={(node) => {
              void actions.setTab("graph");
              if (node) actions.setGraphNode(node);
            }}
          />
        ) : null}
        {composer}
        <StatusBar status={status} connected={state.connected} cost={state.cost} />
      </main>
      {mobile ? <MobileNav view={view} onView={navigate} onMore={() => setSettings(true)} /> : null}
      <CommandPalette
        open={state.paletteOpen}
        onClose={() => actions.togglePalette(false)}
        commands={commands}
      />
      <ShortcutsDialog open={shortcuts} onClose={() => setShortcuts(false)} />
      {assistantOpen ? (
        <AssistantDialog taskText={seed || null} onClose={() => setAssistantOpen(false)} />
      ) : null}
      {settings ? (
        <SettingsDialog
          state={state}
          theme={theme}
          onTheme={setTheme}
          density={state.density}
          onDensity={(density) => actions.setDensity(density)}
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
