import { useEffect, useRef, useState } from "react";

import { artifactPath, exportPath } from "../api/client";
import type { ArtifactItem } from "../api/types";
import { Icon } from "../components/Icons";
import { formatBytes } from "../lib/format";
import { Badge } from "../ui/Badge";
import { buttonClassName } from "../ui/Button";
import { EmptyState } from "../ui/EmptyState";
import { NotebookViewer } from "./NotebookViewer";

import "./ArtifactsPanel.css";

/** Rows per page in the list — a 120-file run must not put 240 buttons in the DOM. */
export const ARTIFACT_PAGE_SIZE = 30;

const ARTIFACT_LABELS: Record<string, string> = {
  report: "Отчёт",
  verdict: "Вердикт",
  metrics: "Метрики",
  trace: "Nextflow trace",
  nextflow_trace: "Nextflow trace",
  ro_crate: "RO-Crate",
  log: "Лог",
  notebook: "Ноутбук (.ipynb)",
  // A file the agent wrote into the session workspace (plot, log, output).
  workspace: "Файл сессии",
};

/** Extensions the browser can render without downloading the file. */
const IMAGE_EXT = new Set(["png", "jpg", "jpeg", "gif", "webp", "svg"]);
const TEXT_EXT = new Set(["json", "jsonld", "txt", "tsv", "csv", "log", "md", "yaml", "yml", "nf"]);

export function artifactLabel(kind: string, key?: string): string {
  // The extension is the honest label for a notebook: a server that files the
  // file under a generic kind still gets the reader's name for it.
  if (key && extensionOf(key) === "ipynb") return "Ноутбук (.ipynb)";
  return ARTIFACT_LABELS[kind] ?? kind;
}

function extensionOf(key: string): string {
  const name = key.split("/").pop() ?? "";
  const dot = name.lastIndexOf(".");
  return dot === -1 ? "" : name.slice(dot + 1).toLowerCase();
}

export function previewKind(key: string): "image" | "text" | "notebook" | null {
  const extension = extensionOf(key);
  if (IMAGE_EXT.has(extension)) return "image";
  // An .ipynb is JSON, but rendering it as raw JSON would hide the cells,
  // outputs and figures that make it evidence (spec §5).
  if (extension === "ipynb") return "notebook";
  if (TEXT_EXT.has(extension)) return "text";
  return null;
}

/**
 * Inline preview of one artifact.
 *
 * Downloading a plot to the Downloads folder just to look at it was the only
 * way to read an artifact: a QC figure, the RO-Crate metadata or the Nextflow
 * trace. Images render directly, text is fetched and shown as a bounded
 * excerpt (the full file stays one download away).
 */
export function ArtifactPreview({
  sessionId,
  item,
  onClose,
}: {
  sessionId: string;
  item: ArtifactItem;
  onClose: () => void;
}) {
  const kind = previewKind(item.key);
  const readsText = kind === "text" || kind === "notebook";
  const [text, setText] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const url = artifactPath(sessionId, item.key, item.kind);

  // A modal dialog takes the focus and gives it back: otherwise the keyboard
  // stays behind the overlay and Escape has nowhere to return to.
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    closeRef.current?.focus();
    return () => previous?.focus?.();
  }, []);

  useEffect(() => {
    if (!readsText) return;
    const controller = new AbortController();
    setText(null);
    setError(null);
    // A trace or a log can be hundreds of megabytes: ask for the head only.
    // The server honours Range (Starlette FileResponse); the slice below is
    // the belt-and-braces for a deployment that does not.
    fetch(url, {
      credentials: "same-origin",
      headers: { Range: "bytes=0-199999" },
      signal: controller.signal,
    })
      .then((response) => {
        if (!response.ok && response.status !== 206) {
          throw new Error(`HTTP ${response.status}`);
        }
        return response.text();
      })
      .then((body) => setText(body.slice(0, 200_000)))
      .catch((reason: unknown) => {
        if (controller.signal.aborted) return;
        setError(reason instanceof Error ? reason.message : "не удалось прочитать файл");
      });
    return () => controller.abort();
  }, [readsText, url]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        onClose();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  return (
    <div
      className="artifact-preview-backdrop"
      role="presentation"
      // Pointer-only dismissal, as in the command palette: the dialog handles
      // Escape, and role="presentation" is deliberately not focusable.
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        className="artifact-preview"
        role="dialog"
        aria-modal="true"
        aria-label={`Предпросмотр: ${artifactLabel(item.kind, item.key)}`}
      >
        <div className="artifact-preview-head">
          <span className="artifact-preview-title">{artifactLabel(item.kind, item.key)}</span>
          <span className="artifact-preview-key mono">{item.key}</span>
          <button
            ref={closeRef}
            type="button"
            className="icon-btn artifact-preview-close"
            aria-label="Закрыть предпросмотр"
            onClick={onClose}
          >
            <Icon name="close" size={14} />
          </button>
        </div>
        <div className="artifact-preview-body">
          {kind === "image" ? (
            <img
              className="artifact-preview-image"
              src={url}
              alt={artifactLabel(item.kind, item.key)}
            />
          ) : null}
          {readsText && error ? <p className="artifact-preview-error">{error}</p> : null}
          {readsText && !error && text === null ? (
            <p className="artifact-preview-hint">Читаю файл…</p>
          ) : null}
          {kind === "text" && text !== null ? (
            <pre className="artifact-preview-text">{text}</pre>
          ) : null}
          {kind === "notebook" && text !== null ? <NotebookViewer source={text} /> : null}
          {kind === null ? (
            <p className="artifact-preview-hint">
              Для этого формата предпросмотра нет — скачайте файл.
            </p>
          ) : null}
        </div>
      </div>
    </div>
  );
}

export function ArtifactsPanel({
  sessionId,
  artifacts,
}: {
  sessionId: string | null;
  artifacts: ArtifactItem[];
}) {
  const [preview, setPreview] = useState<ArtifactItem | null>(null);
  const [visible, setVisible] = useState(ARTIFACT_PAGE_SIZE);
  // A preview belongs to the session it was opened in: keeping it across a
  // switch made the dialog request the old key from the new session (404).
  useEffect(() => {
    setPreview(null);
    setVisible(ARTIFACT_PAGE_SIZE);
  }, [sessionId]);
  return (
    <>
      <aside className="panel artifacts-panel" aria-labelledby="artifacts-title">
        <div className="panel-head artifacts-head">
          <h2 className="artifacts-title" id="artifacts-title">
            Артефакты
          </h2>
          <div className="artifacts-head-actions">
            {sessionId && artifacts.length > 0 ? (
              <Badge className="artifacts-count">{artifacts.length}</Badge>
            ) : null}
            {sessionId ? (
              <a
                className={buttonClassName({ variant: "ghost", size: "sm" })}
                href={exportPath(sessionId)}
                download={`loom-${sessionId}.zip`}
                title="Скачать отчёт, артефакты, файлы workspace и журнал одним zip"
              >
                <Icon name="download" size={14} />
                Скачать всё
              </a>
            ) : null}
          </div>
        </div>

        {!sessionId || artifacts.length === 0 ? (
          <EmptyState
            compact
            className="artifacts-empty"
            title="Артефактов пока нет"
            description={
              sessionId
                ? "Файлы появятся после запуска процессов."
                : "Откройте анализ, чтобы увидеть его файлы."
            }
          />
        ) : (
          <ul className="artifact-list">
            {artifacts.slice(0, visible).map((artifact) => {
              const label = artifactLabel(artifact.kind, artifact.key);
              return (
                <li className="artifact-item" key={`${artifact.kind}-${artifact.key}`}>
                  <div className="artifact-text">
                    <span className="artifact-label">{label}</span>
                    <span className="artifact-key mono" title={artifact.key}>
                      {artifact.key}
                    </span>
                  </div>
                  <div className="artifact-side">
                    <span className="artifact-size mono">{formatBytes(artifact.size)}</span>
                    {artifact.exists && previewKind(artifact.key) ? (
                      <button
                        type="button"
                        className={buttonClassName({ variant: "ghost", size: "sm" })}
                        onClick={() => setPreview(artifact)}
                      >
                        <Icon name="search" size={14} />
                        Открыть
                      </button>
                    ) : null}
                    {artifact.exists ? (
                      <a
                        className={buttonClassName({ variant: "ghost", size: "sm" })}
                        href={artifactPath(sessionId, artifact.key, artifact.kind)}
                        download={artifact.key.split("/").pop() ?? "artifact"}
                      >
                        <Icon name="download" size={14} />
                        Скачать
                      </a>
                    ) : (
                      <Badge tone="idle">нет на диске</Badge>
                    )}
                  </div>
                </li>
              );
            })}
          </ul>
        )}

        {sessionId && artifacts.length > visible ? (
          <button
            type="button"
            className="artifacts-more"
            onClick={() => setVisible((count) => count + ARTIFACT_PAGE_SIZE)}
          >
            Показать ещё {Math.min(ARTIFACT_PAGE_SIZE, artifacts.length - visible)}
          </button>
        ) : null}
      </aside>
      {preview && sessionId ? (
        <ArtifactPreview sessionId={sessionId} item={preview} onClose={() => setPreview(null)} />
      ) : null}
    </>
  );
}
