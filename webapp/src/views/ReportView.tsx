import { useEffect, useMemo, useState, type ComponentProps } from "react";
import ReactMarkdown, { type Components, type ExtraProps } from "react-markdown";
import remarkGfm from "remark-gfm";

import { api, artifactPath } from "../api/client";
import type { ArtifactItem, SessionSummary, Verdict } from "../api/types";
import { MODE_FULL_LABEL, modeOf } from "../lib/mode";
import { AssistantDialog } from "../components/AssistantDialog";
import { Icon } from "../components/Icons";
import { ShareDialog } from "../components/ShareDialog";
import type { AppState } from "../store/appStore";
import { Button, buttonClassName } from "../ui/Button";
import { EmptyState } from "../ui/EmptyState";
import { IconButton } from "../ui/IconButton";
import { PageHeader } from "../ui/PageHeader";
import { parseReportOutline, type ReportSection } from "../ui/reportOutline";

import "./ReportView.css";

type CopyState = "idle" | "ok" | "error";

const COPY_LABEL: Record<CopyState, string> = {
  idle: "Копировать",
  ok: "Скопировано",
  error: "Не скопировано",
};

type HeadingProps = ComponentProps<"h2"> & ExtraProps;

export function ReportView({ state, onReload }: { state: AppState; onReload: () => void }) {
  const [copyState, setCopyState] = useState<CopyState>("idle");
  const [sectionCopy, setSectionCopy] = useState<{ id: string; ok: boolean } | null>(null);
  const [shareOpen, setShareOpen] = useState(false);
  const [assistantKind, setAssistantKind] = useState<"design" | "biology" | null>(null);
  const report = state.report;
  const sessionId = state.current?.session.session_id ?? null;
  const hasReport = state.current?.session.has_report ?? false;
  const reportArtifact = state.artifacts.find((artifact) => artifact.kind === "report");
  const downloadHref =
    sessionId && reportArtifact?.exists ? artifactPath(sessionId, reportArtifact.key) : null;

  const sections = useMemo(() => parseReportOutline(report ?? ""), [report]);
  const toc = useMemo(
    () => sections.filter((section) => section.level === 2 || section.level === 3),
    [sections],
  );
  const byLine = useMemo(
    () => new Map(sections.map((section) => [section.line, section])),
    [sections],
  );

  useEffect(() => {
    if (copyState === "idle") return;
    const timer = window.setTimeout(() => setCopyState("idle"), 2000);
    return () => window.clearTimeout(timer);
  }, [copyState]);

  useEffect(() => {
    if (!sectionCopy) return;
    const timer = window.setTimeout(() => setSectionCopy(null), 2000);
    return () => window.clearTimeout(timer);
  }, [sectionCopy]);

  const copyReport = async (): Promise<void> => {
    if (!report) return;
    try {
      await navigator.clipboard.writeText(report);
      setCopyState("ok");
    } catch {
      setCopyState("error");
    }
  };

  const copySection = async (section: ReportSection): Promise<void> => {
    try {
      await navigator.clipboard.writeText(section.markdown);
      setSectionCopy({ id: section.id, ok: true });
    } catch {
      setSectionCopy({ id: section.id, ok: false });
    }
  };

  const jumpTo = (section: ReportSection): void => {
    const target = document.getElementById(section.id);
    if (!target) return;
    target.scrollIntoView({ block: "start" });
    target.focus({ preventScroll: true });
  };

  const components = useMemo<Components>(() => {
    const anchorId = (line: number | undefined): string | undefined => {
      if (line === undefined) return undefined;
      return byLine.get(line)?.id;
    };

    const h2 = ({ node, children, ...props }: HeadingProps) => {
      const id = anchorId(node?.position?.start.line);
      return (
        <h2 id={id} tabIndex={id ? -1 : undefined} {...props}>
          {children}
        </h2>
      );
    };
    const h3 = ({ node, children, ...props }: HeadingProps) => {
      const id = anchorId(node?.position?.start.line);
      return (
        <h3 id={id} tabIndex={id ? -1 : undefined} {...props}>
          {children}
        </h3>
      );
    };

    return {
      h2,
      h3,
      a: ({ node, href, title, children }) => {
        void node;
        const external =
          typeof href === "string" && (href.startsWith("http://") || href.startsWith("https://"));
        return (
          <a
            href={href}
            title={title}
            target={external ? "_blank" : undefined}
            rel={external ? "noreferrer noopener" : undefined}
          >
            {children}
          </a>
        );
      },
      table: ({ node, children }) => {
        void node;
        return (
          <div className="report-table-wrap">
            <table>{children}</table>
          </div>
        );
      },
    };
  }, [byLine]);

  return (
    <section className="report panel" aria-labelledby="report-title">
      <PageHeader
        id="report-title"
        className="report-header"
        title="Отчёт"
        description={hasReport ? "Markdown · готов" : "Markdown · ещё не готов"}
        actions={
          <div className="report-actions">
            <Button variant="ghost" size="sm" onClick={onReload} disabled={state.reportLoading}>
              <Icon name="refresh" size={14} />
              {state.reportLoading ? "Обновляю…" : "Обновить"}
            </Button>
            {sessionId ? (
              <a
                className={buttonClassName({ variant: "ghost", size: "sm" })}
                href={api.exportUrl(sessionId)}
                download={`loom-${sessionId.slice(0, 8)}.zip`}
                title="Скачать пакет: отчёт, verdict, RO-Crate, аудит и manifest"
              >
                <Icon name="download" size={14} />
                Экспорт
              </a>
            ) : null}
            {sessionId ? (
              <Button variant="ghost" size="sm" onClick={() => setAssistantKind("design")}>
                <Icon name="list" size={14} />
                Дизайн
              </Button>
            ) : null}
            {sessionId ? (
              <Button
                variant="ghost"
                size="sm"
                onClick={() => setAssistantKind("biology")}
                disabled={!hasReport}
                title={hasReport ? "Биологическая интерпретация" : "Сначала нужен отчёт"}
              >
                <Icon name="report" size={14} />
                Биология
              </Button>
            ) : null}
            {sessionId ? (
              <Button variant="ghost" size="sm" onClick={() => setShareOpen(true)}>
                <Icon name="share" size={14} />
                Поделиться
              </Button>
            ) : null}
            {downloadHref ? (
              <a
                className={buttonClassName({ variant: "ghost", size: "sm" })}
                href={downloadHref}
                download={`loom-report-${(sessionId ?? "session").slice(0, 8)}.md`}
              >
                <Icon name="download" size={14} />
                Скачать .md
              </a>
            ) : null}
            <Button
              variant="ghost"
              size="sm"
              onClick={() => void copyReport()}
              disabled={!report}
              title="Скопировать отчёт в буфер обмена"
            >
              <Icon name={copyState === "ok" ? "check" : "report"} size={14} />
              <span aria-live="polite">{COPY_LABEL[copyState]}</span>
            </Button>
          </div>
        }
      />

      {sessionId ? (
        <ProvenancePassport
          session={state.current?.session ?? null}
          verdict={state.current?.verdict ?? null}
          artifacts={state.artifacts}
          sessionId={sessionId}
        />
      ) : null}

      <div className="report-body" aria-busy={state.reportLoading}>
        {state.reportLoading && !report ? (
          <ReportSkeleton />
        ) : report ? (
          <div className={toc.length > 0 ? "report-layout" : "report-layout report-layout-plain"}>
            {toc.length > 0 ? (
              <nav className="report-toc" aria-label="Содержание отчёта">
                <p className="report-toc-title">Содержание</p>
                <ol className="report-toc-list">
                  {toc.map((section) => {
                    const copied = sectionCopy?.id === section.id && sectionCopy.ok;
                    return (
                      <li key={section.id} className="report-toc-item" data-level={section.level}>
                        <button
                          type="button"
                          className="report-toc-link"
                          onClick={() => jumpTo(section)}
                        >
                          {section.text}
                        </button>
                        <IconButton
                          size="sm"
                          className="report-toc-copy"
                          label={
                            copied ? "Раздел скопирован" : `Скопировать раздел «${section.text}»`
                          }
                          onClick={() => void copySection(section)}
                        >
                          <Icon name={copied ? "check" : "report"} size={13} />
                        </IconButton>
                      </li>
                    );
                  })}
                </ol>
                <span className="ui-sr-only" role="status">
                  {sectionCopy
                    ? sectionCopy.ok
                      ? "Раздел скопирован"
                      : "Не удалось скопировать раздел"
                    : ""}
                </span>
              </nav>
            ) : null}

            <article className="md report-md">
              <ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>
                {report}
              </ReactMarkdown>
            </article>
          </div>
        ) : (
          <EmptyState
            className="report-empty"
            icon={<Icon name="report" size={20} />}
            title="Отчёт ещё не готов"
            description={
              hasReport
                ? "Отчёт сформирован на сервере. Загрузите его, чтобы прочитать."
                : "Отчёт появится после утверждения вывода (approve_conclusion)."
            }
            action={
              hasReport ? (
                <Button size="sm" onClick={onReload} disabled={state.reportLoading}>
                  Загрузить отчёт
                </Button>
              ) : undefined
            }
          />
        )}
      </div>
      {shareOpen && sessionId ? (
        <ShareDialog sessionId={sessionId} onClose={() => setShareOpen(false)} />
      ) : null}
      {assistantKind && sessionId ? (
        <AssistantDialog
          sessionId={sessionId}
          initialKind={assistantKind}
          taskText={state.current?.session.task_text ?? null}
          analysisYaml={state.current?.analysis_yaml ?? null}
          dataDir={state.current?.session.data_dir ?? null}
          onClose={() => setAssistantKind(null)}
        />
      ) : null}
    </section>
  );
}

/** The evidence passport: what makes this result trustworthy at a glance. */
function ProvenancePassport({
  session,
  verdict,
  artifacts,
  sessionId,
}: {
  session: SessionSummary | null;
  verdict: Verdict | null;
  artifacts: ArtifactItem[];
  sessionId: string | null;
}) {
  const authoritative = modeOf(session?.mode) === "reproduce";
  const crate = artifacts.find((artifact) => artifact.kind === "ro_crate" && artifact.exists);
  const trace = artifacts.find(
    (artifact) =>
      (artifact.kind === "trace" || artifact.kind === "nextflow_trace") && artifact.exists,
  );
  const present = artifacts.filter((artifact) => artifact.exists).length;
  return (
    <section className="passport" aria-labelledby="passport-title">
      <div className="passport-head">
        <span className="passport-badge" data-tone={authoritative ? "ok" : "info"}>
          <Icon name={authoritative ? "check" : "search"} size={13} />
          <span id="passport-title">
            {authoritative ? "Машинно подтверждённый прогон" : "Исследовательский прогон"}
          </span>
        </span>
        {verdict?.verdict ? <span className="passport-verdict">{verdict.verdict}</span> : null}
      </div>
      <dl className="passport-facts">
        <div>
          <dt>Пайплайн</dt>
          <dd className="mono">{session?.pipeline_name ?? "—"}</dd>
        </div>
        <div>
          <dt>Режим</dt>
          <dd>{MODE_FULL_LABEL[modeOf(session?.mode)]}</dd>
        </div>
        <div>
          <dt>Доказательства</dt>
          <dd>
            {crate ? "RO-Crate 1.1" : "RO-Crate ещё нет"}
            {trace ? " · Nextflow trace" : ""}
          </dd>
        </div>
        <div>
          <dt>Артефакты</dt>
          <dd>{present}</dd>
        </div>
      </dl>
      {sessionId && crate ? (
        <a
          className={buttonClassName({ variant: "ghost", size: "sm" })}
          href={api.exportUrl(sessionId)}
          download={`loom-${sessionId.slice(0, 8)}.zip`}
          title="Скачать пакет: отчёт, verdict, RO-Crate, аудит и manifest"
        >
          <Icon name="download" size={14} />
          Пакет доказательств
        </a>
      ) : null}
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
