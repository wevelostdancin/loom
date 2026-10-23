import { useEffect, useMemo, useState } from "react";

import { Composer, type ComposerInput } from "./components/Composer";
import { Header } from "./components/Header";
import { Icon } from "./components/Icons";
import { Rail, type ShellView } from "./components/Rail";
import { SettingsDialog } from "./components/SettingsDialog";
import { Sidebar } from "./components/Sidebar";
import { StatusBar } from "./components/StatusBar";
import { Toasts } from "./components/Toasts";
import { Transcript } from "./components/Transcript";
import { foldEvents } from "./lib/events";
import { taskTitle } from "./lib/format";
import { actions, useAppState } from "./store/appStore";
import { ArtifactsPanel } from "./views/ArtifactsPanel";
import { BatchView } from "./views/BatchView";
import { CostView } from "./views/CostView";
import { GraphView } from "./views/GraphView";
import { HistoryView } from "./views/HistoryView";
import { LoginView } from "./views/LoginView";
import { PipelinesView } from "./views/PipelinesView";
import { ReportView } from "./views/ReportView";

type Theme = "dark" | "light";

function useTheme(): [Theme, (theme: Theme) => void] {
  const [theme, setTheme] = useState<Theme>(() => {
    const stored = localStorage.getItem("loom-theme");
    return stored === "light" ? "light" : "dark";
  });
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    localStorage.setItem("loom-theme", theme);
  }, [theme]);
  return [theme, setTheme];
}

function Welcome({ onSend, busy }: { onSend: (input: ComposerInput) => void; busy: boolean }) {
  return (
    <div className="content">
      <div style={{ padding: "26px 0 10px" }}>
        <h2 style={{ margin: 0, fontSize: 22, lineHeight: "30px", letterSpacing: "-0.01em" }}>
          Что проанализируем?
        </h2>
        <p style={{ margin: "6px 0 0", color: "var(--loom-label-3)", fontSize: 14 }}>
          Опишите задачу словами — Loom подберёт пайплайн из реестра, покажет план и параметры на
          утверждение, запустит Nextflow и соберёт отчёт с провенансом.
        </p>
      </div>
      <Composer onSend={onSend} busy={busy} />
      <div
        style={{
          marginTop: 22,
          display: "grid",
          gap: 8,
          fontSize: 13,
          color: "var(--loom-label-caption)",
        }}
      >
        <div>Например:</div>
        {[
          "Дифференциальная экспрессия риса: 12 образцов, контраст salt_vs_control, референс ASM465v1",
          "16S-метагеномика почвы, парные риды, 3 биогруппы",
          "Проверьте выбранный ранее пайплайн и параметры запуска для образца S1",
        ].map((hint) => (
          <div key={hint} style={{ display: "flex", gap: 8, alignItems: "flex-start" }}>
            <Icon name="chevron" size={14} />
            <span>{hint}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

export function App() {
  const state = useAppState();
  const [theme, setTheme] = useTheme();
  const [view, setView] = useState<ShellView>("sessions");
  const [settings, setSettings] = useState(false);
  const [sending, setSending] = useState(false);
  const [answering, setAnswering] = useState(false);

  useEffect(() => {
    void actions.boot();
  }, []);

  const fold = useMemo(
    () => state.fold ?? foldEvents(state.events, state.current?.pending),
    [state.fold, state.events, state.current?.pending],
  );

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

  const current = state.current;
  const status = current?.session.status ?? null;
  const title = current ? taskTitle(current.session.task_text, current.session.session_id) : null;
  const liveGraph = view === "sessions" && Boolean(state.currentId) && state.tab === "transcript";

  const send = async (input: ComposerInput) => {
    setSending(true);
    try {
      await actions.sendTask(input);
      setView("sessions");
    } finally {
      setSending(false);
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

  const composer =
    view === "sessions" && state.currentId && state.tab === "transcript" ? (
      fold.pending ? (
        <div
          className="composer-wrap"
          style={{
            fontSize: 12,
            color: "var(--loom-label-caption)",
            textAlign: "center",
            paddingBottom: 14,
          }}
        >
          Примите решение по точке утверждения, чтобы продолжить
        </div>
      ) : (
        <Composer onSend={(input) => void send(input)} busy={sending} />
      )
    ) : null;

  const body = () => {
    if (view === "batch")
      return <BatchView onOpen={(id) => (id ? void actions.openSession(id) : undefined)} />;
    if (view === "pipelines") return <PipelinesView />;
    if (view === "history")
      return <HistoryView state={state} onOpen={(id) => id && void actions.openSession(id)} />;
    if (!state.currentId) return <Welcome onSend={(input) => void send(input)} busy={sending} />;
    if (state.loadingSession && !current) {
      return (
        <div className="content">
          <div className="skeleton" style={{ height: 24, marginBottom: 12 }} />
          <div className="skeleton" style={{ height: 16, marginBottom: 8, width: "70%" }} />
          <div className="skeleton" style={{ height: 16, width: "45%" }} />
        </div>
      );
    }
    switch (state.tab) {
      case "graph":
        return (
          <div className="content-wide">
            <GraphView fold={fold} status={status} />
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
      default:
        return (
          <div className="content">
            <Transcript
              state={state}
              fold={fold}
              busy={answering}
              onApprove={(choice) => void answer("approve", { choice })}
              onReject={(comment) => void answer("reject", { comment })}
            />
          </div>
        );
    }
  };

  return (
    <div className="app">
      <Rail
        view={view}
        onView={(next) => {
          setView(next);
          actions.toggleSidebar(false);
        }}
        theme={theme}
        onToggleTheme={() => setTheme(theme === "dark" ? "light" : "dark")}
        live={state.connected}
        onOpenSettings={() => setSettings(true)}
      />
      <Sidebar
        state={state}
        onOpen={(id) => {
          setView("sessions");
          void actions.openSession(id);
        }}
        onNew={() => {
          setView("sessions");
          actions.resetSession();
        }}
        onFilter={(statusFilter) => actions.setStatusFilter(statusFilter)}
        onQuery={(q) => actions.setQuery(q)}
        onClose={() => actions.toggleSidebar(false)}
      />
      <main className="main">
        <Header
          title={
            view === "sessions"
              ? title
              : view === "batch"
                ? "Батч"
                : view === "pipelines"
                  ? "Пайплайны"
                  : "История"
          }
          status={view === "sessions" ? status : null}
          sessionId={view === "sessions" ? state.currentId : null}
          updatedAt={current?.session.updated_at ?? null}
          connected={state.connected}
          tab={state.tab}
          onTab={(tab) => void actions.setTab(tab)}
          onToggleSidebar={() => actions.toggleSidebar()}
          onRefresh={() => {
            void actions.refreshDetail();
            void actions.refreshSessions();
          }}
          busy={state.loadingSession}
        />
        <div className={`main-body${liveGraph ? " with-graph" : ""}`}>
          {liveGraph ? (
            <div className="graph-split">
              <div className="graph-split-main">
                <div className="graph-split-scroll">{body()}</div>
                {composer}
              </div>
              <aside className="live-graph" aria-label="Ход выполнения сессии">
                <GraphView key={state.currentId ?? "current"} fold={fold} status={status} compact />
              </aside>
            </div>
          ) : (
            body()
          )}
        </div>
        {liveGraph ? null : composer}
        <StatusBar
          status={status}
          connected={state.connected}
          lastSeq={state.lastSeq}
          eventCount={state.events.length}
          cost={state.cost}
          theme={theme}
        />
      </main>
      <Toasts items={state.toasts} onDismiss={(id) => actions.dismissToast(id)} />
      {settings ? (
        <SettingsDialog
          state={state}
          theme={theme}
          onTheme={setTheme}
          onClose={() => setSettings(false)}
        />
      ) : null}
    </div>
  );
}
