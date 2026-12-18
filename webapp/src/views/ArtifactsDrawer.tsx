import { useEffect, useMemo, useRef, useState } from "react";

import { artifactPath, exportPath } from "../api/client";
import type { ArtifactItem } from "../api/types";
import { Icon } from "../components/Icons";
import { formatBytes } from "../lib/format";
import { Badge } from "../ui/Badge";
import { buttonClassName } from "../ui/Button";
import { EmptyState } from "../ui/EmptyState";
import { IconButton } from "../ui/IconButton";
import { ARTIFACT_PAGE_SIZE, ArtifactPreview, artifactLabel, previewKind } from "./ArtifactsPanel";

import "./ArtifactsDrawer.css";

type SortKey = "kind" | "name" | "size";

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), summary, [tabindex]:not([tabindex="-1"])';

function fileName(key: string): string {
  return key.split("/").pop() ?? key;
}

/**
 * Artifacts as an overlay instead of a permanent 300px column (audit 05 A3).
 *
 * The report keeps the full reading measure; the list opens on demand from
 * report/tokens and stays reachable in the transcript inspector. Rows are
 * collapsed by default and paged, so a 120-file run does not leave 240 tab
 * stops in the DOM (A4). Search/sort and copy-path make a long list usable
 * without expanding everything (A21/A22).
 */
export function ArtifactsDrawer({
  open,
  onClose,
  sessionId,
  artifacts,
}: {
  open: boolean;
  onClose: () => void;
  sessionId: string | null;
  artifacts: ArtifactItem[];
}) {
  const [query, setQuery] = useState("");
  const [sort, setSort] = useState<SortKey>("kind");
  const [visible, setVisible] = useState(ARTIFACT_PAGE_SIZE);
  const [preview, setPreview] = useState<ArtifactItem | null>(null);
  const panelRef = useRef<HTMLElement>(null);
  const searchRef = useRef<HTMLInputElement>(null);
  const restoreRef = useRef<HTMLElement | null>(null);
  const onCloseRef = useRef(onClose);
  const previewRef = useRef(preview);
  onCloseRef.current = onClose;
  previewRef.current = preview;

  const sorted = useMemo(() => {
    const needle = query.trim().toLowerCase();
    const matches = artifacts.filter(
      (artifact) =>
        !needle ||
        artifact.key.toLowerCase().includes(needle) ||
        artifactLabel(artifact.kind, artifact.key).toLowerCase().includes(needle),
    );
    return matches.sort((a, b) => {
      if (sort === "size") return (b.size ?? 0) - (a.size ?? 0);
      if (sort === "name") return fileName(a.key).localeCompare(fileName(b.key));
      const byLabel = artifactLabel(a.kind, a.key).localeCompare(artifactLabel(b.kind, b.key));
      return byLabel || a.key.localeCompare(b.key);
    });
  }, [artifacts, query, sort]);

  useEffect(() => {
    if (!open) return;
    restoreRef.current = document.activeElement as HTMLElement | null;
    setQuery("");
    setSort("kind");
    setVisible(ARTIFACT_PAGE_SIZE);
    setPreview(null);
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    const frame = window.requestAnimationFrame(() => searchRef.current?.focus());
    const onKeyDown = (event: KeyboardEvent) => {
      // A palette above this drawer owns Escape/Tab. The hotkey gate prevents
      // opening it while the drawer is up, but never let one Escape dismiss both.
      if (document.querySelector('[role="dialog"][aria-label="Команды"]')) return;
      // The inline preview owns Escape while it is open; its own handler closes
      // it, and only the next Escape closes the drawer behind it.
      if (event.key === "Escape") {
        if (previewRef.current) return;
        event.preventDefault();
        onCloseRef.current();
        return;
      }
      if (event.key !== "Tab" || event.isComposing || previewRef.current) return;
      const panel = panelRef.current;
      if (!panel) return;
      const items = Array.from(panel.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(
        (element) => element.offsetParent !== null,
      );
      const first = items[0];
      const last = items[items.length - 1];
      if (!first || !last) return;
      const active = document.activeElement as HTMLElement | null;
      const inside = active ? panel.contains(active) : false;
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
    return () => {
      window.cancelAnimationFrame(frame);
      document.removeEventListener("keydown", onKeyDown);
      document.body.style.overflow = previousOverflow;
      restoreRef.current?.focus?.();
    };
  }, [open]);

  const copy = async (text: string): Promise<void> => {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      // A blocked clipboard (insecure origin) must not break the list.
    }
  };

  if (!open) return null;

  return (
    <>
      <div
        className="artifacts-drawer-backdrop"
        role="presentation"
        onMouseDown={(event) => {
          if (event.target === event.currentTarget) onClose();
        }}
      />
      <aside
        className="artifacts-drawer"
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="artifacts-drawer-title"
      >
        <div className="artifacts-drawer-head">
          <h2 id="artifacts-drawer-title">Артефакты</h2>
          {sessionId && artifacts.length > 0 ? <Badge>{artifacts.length}</Badge> : null}
          <IconButton
            label="Закрыть артефакты"
            size="sm"
            className="artifacts-drawer-close"
            onClick={onClose}
          >
            <Icon name="close" size={14} />
          </IconButton>
        </div>

        <div className="artifacts-drawer-tools">
          <input
            ref={searchRef}
            type="search"
            className="artifacts-drawer-search"
            aria-label="Поиск артефактов"
            placeholder="Поиск по имени или пути"
            value={query}
            onChange={(event) => {
              setQuery(event.target.value);
              setVisible(ARTIFACT_PAGE_SIZE);
            }}
          />
          <select
            className="artifacts-drawer-sort"
            aria-label="Сортировка"
            value={sort}
            onChange={(event) => setSort(event.target.value as SortKey)}
          >
            <option value="kind">По типу</option>
            <option value="name">По имени</option>
            <option value="size">По размеру</option>
          </select>
          {sessionId && artifacts.length > 0 ? (
            <button
              type="button"
              className={buttonClassName({ variant: "ghost", size: "sm" })}
              onClick={() => void copy(artifacts.map((item) => item.key).join("\n"))}
              title="Скопировать все пути в буфер обмена"
            >
              <Icon name="copy" size={14} />
              Все пути
            </button>
          ) : null}
        </div>

        <div className="artifacts-drawer-body">
          {!sessionId || artifacts.length === 0 ? (
            <EmptyState
              compact
              title="Артефактов пока нет"
              description={
                sessionId
                  ? "Файлы появятся после запуска процессов."
                  : "Откройте анализ, чтобы увидеть его файлы."
              }
            />
          ) : sorted.length === 0 ? (
            <EmptyState compact title="Ничего не найдено" description="Измените запрос поиска." />
          ) : (
            <ul className="artifact-drawer-list">
              {sorted.slice(0, visible).map((item) => {
                const key = `${item.kind}-${item.key}`;
                const label = artifactLabel(item.kind, item.key);
                return (
                  <li className="artifact-drawer-item" key={key}>
                    <details>
                      <summary>
                        <span className="artifact-drawer-label">{label}</span>
                        <span className="artifact-drawer-key mono" title={item.key}>
                          {fileName(item.key)}
                        </span>
                        <span className="artifact-drawer-size mono">{formatBytes(item.size)}</span>
                      </summary>
                      <div className="artifact-drawer-actions">
                        <span className="artifact-drawer-path mono">{item.key}</span>
                        {item.exists && previewKind(item.key) ? (
                          <button
                            type="button"
                            className={buttonClassName({ variant: "secondary", size: "sm" })}
                            onClick={() => setPreview(item)}
                          >
                            <Icon name="search" size={14} />
                            Открыть
                          </button>
                        ) : null}
                        <button
                          type="button"
                          className={buttonClassName({ variant: "secondary", size: "sm" })}
                          onClick={() => void copy(item.key)}
                          aria-label={`Скопировать путь ${item.key}`}
                        >
                          <Icon name="copy" size={14} />
                          Скопировать путь
                        </button>
                        {item.exists && sessionId ? (
                          <a
                            href={artifactPath(sessionId, item.key, item.kind)}
                            download={fileName(item.key)}
                            className={buttonClassName({ variant: "secondary", size: "sm" })}
                          >
                            <Icon name="download" size={14} />
                            Скачать
                          </a>
                        ) : null}
                      </div>
                    </details>
                  </li>
                );
              })}
            </ul>
          )}
          {sorted.length > visible ? (
            <button
              type="button"
              className="artifacts-drawer-more"
              onClick={() => setVisible((count) => count + ARTIFACT_PAGE_SIZE)}
            >
              Показать ещё {Math.min(ARTIFACT_PAGE_SIZE, sorted.length - visible)}
            </button>
          ) : null}
        </div>

        {sessionId ? (
          <div className="artifacts-drawer-foot">
            <a
              className={buttonClassName({ variant: "ghost", size: "sm" })}
              href={exportPath(sessionId)}
              download={`loom-${sessionId}.zip`}
            >
              <Icon name="download" size={14} />
              Скачать всё
            </a>
          </div>
        ) : null}
      </aside>

      {preview && sessionId ? (
        <ArtifactPreview sessionId={sessionId} item={preview} onClose={() => setPreview(null)} />
      ) : null}
    </>
  );
}
