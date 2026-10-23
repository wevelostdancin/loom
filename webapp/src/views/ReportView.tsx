import { useEffect, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

import { artifactPath } from "../api/client";
import { Icon } from "../components/Icons";
import type { AppState } from "../store/appStore";
import "./ReportView.css";

type CopyState = "idle" | "ok" | "error";

const COPY_LABEL: Record<CopyState, string> = {
  idle: "Копировать",
  ok: "Скопировано",
  error: "Не скопировано",
};

export function ReportView({ state, onReload }: { state: AppState; onReload: () => void }) {
  const [copyState, setCopyState] = useState<CopyState>("idle");
  const report = state.report;
  const sessionId = state.current?.session.session_id ?? null;
  const hasReport = state.current?.session.has_report ?? false;
  const reportArtifact = state.artifacts.find((artifact) => artifact.kind === "report");
  const downloadHref =
    sessionId && reportArtifact?.exists ? artifactPath(sessionId, reportArtifact.key) : null;

  useEffect(() => {
    if (copyState === "idle") return;
    const timer = window.setTimeout(() => setCopyState("idle"), 2000);
    return () => window.clearTimeout(timer);
  }, [copyState]);

  const copyReport = async (): Promise<void> => {
    if (!report) return;
    try {
      await navigator.clipboard.writeText(report);
      setCopyState("ok");
    } catch {
      setCopyState("error");
    }
  };

  return (
    <section className="report panel" aria-labelledby="report-title">
      <header className="panel-head report-head">
        <h2 className="report-title" id="report-title">
          Отчёт
        </h2>
        <span className="report-meta">
          {hasReport ? "Markdown · сформирован" : "Markdown · ещё не готов"}
        </span>
        <div className="report-actions">
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={onReload}
            disabled={state.reportLoading}
            aria-label="Обновить отчёт"
          >
            <Icon name="refresh" size={14} />
            {state.reportLoading ? "Обновляю…" : "Обновить"}
          </button>
          {downloadHref ? (
            <a
              className="btn btn-ghost btn-sm"
              href={downloadHref}
              download={`loom-report-${(sessionId ?? "session").slice(0, 8)}.md`}
              aria-label="Скачать отчёт в формате Markdown"
            >
              <Icon name="download" size={14} />
              Скачать .md
            </a>
          ) : null}
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={() => void copyReport()}
            disabled={!report}
            aria-label="Скопировать исходный Markdown отчёта"
          >
            <Icon name={copyState === "ok" ? "check" : "report"} size={14} />
            <span aria-live="polite">{COPY_LABEL[copyState]}</span>
          </button>
        </div>
      </header>

      <div className="report-body">
        {state.reportLoading && !report ? (
          <ReportSkeleton />
        ) : report ? (
          <article className="md">
            <ReactMarkdown
              remarkPlugins={[remarkGfm]}
              components={{
                a: ({ href, children }) => {
                  const external = typeof href === "string" && /^https?:\/\//.test(href);
                  return (
                    <a
                      href={href}
                      target={external ? "_blank" : undefined}
                      rel={external ? "noreferrer noopener" : undefined}
                    >
                      {children}
                    </a>
                  );
                },
              }}
            >
              {report}
            </ReactMarkdown>
          </article>
        ) : (
          <div className="empty report-empty">
            <div>
              <div className="empty-title">Отчёт ещё не готов.</div>
              {hasReport
                ? "Отчёт сформирован на сервере. Нажмите «Обновить», чтобы загрузить его."
                : "Отчёт появится после утверждения вывода (approve_conclusion)."}
            </div>
          </div>
        )}
      </div>
    </section>
  );
}

function ReportSkeleton() {
  return (
    <div className="report-skeleton" role="status">
      <span className="report-skeleton-caption">Загружаю отчёт…</span>
      <div className="skeleton" aria-hidden="true" />
      <div className="skeleton" aria-hidden="true" />
      <div className="skeleton" aria-hidden="true" />
      <div className="skeleton" aria-hidden="true" />
      <div className="skeleton" aria-hidden="true" />
    </div>
  );
}
