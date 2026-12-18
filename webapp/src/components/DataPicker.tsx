import { useEffect, useRef, useState } from "react";

import { api } from "../api/client";
import type { DataListing, DataRoot } from "../api/types";
import { Button } from "../ui/Button";
import { IconButton } from "../ui/IconButton";
import { Icon } from "./Icons";

/** Pick a folder from the configured mounted roots; never a free-form path. */
export function DataPicker({
  onSelect,
  onClose,
}: {
  onSelect: (path: string) => void;
  onClose: () => void;
}) {
  const [roots, setRoots] = useState<DataRoot[]>([]);
  const [root, setRoot] = useState<DataRoot | null>(null);
  const [listing, setListing] = useState<DataListing | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const panelRef = useRef<HTMLDivElement>(null);
  // A stable handle: the focus effect must not re-run (and steal the focus
  // again) when the parent re-renders with a new onClose identity.
  const closeRef = useRef(onClose);
  closeRef.current = onClose;

  useEffect(() => {
    let alive = true;
    api
      .dataRoots()
      .then((result) => {
        if (!alive) return;
        setRoots(result.roots);
        setLoading(false);
        if (result.roots.length === 1 && result.roots[0]) void openRoot(result.roots[0]);
      })
      .catch((cause) => {
        if (!alive) return;
        setError(cause instanceof Error ? cause.message : String(cause));
        setLoading(false);
      });
    return () => {
      alive = false;
    };
    // openRoot is stable enough for a one-shot load; it only uses setters.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // A modal dialog owns the keyboard: focus moves in on open, Tab cycles
  // inside, and Escape returns it to whatever opened the picker. Without this
  // the background stayed focusable even though it is `aria-modal`.
  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    panelRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing) return;
      if (event.key === "Escape") {
        event.stopPropagation();
        closeRef.current();
        return;
      }
      if (event.key !== "Tab" || !panelRef.current) return;
      const focusable = panelRef.current.querySelectorAll<HTMLElement>(
        'button:not([disabled]), [href], input:not([disabled]), select, textarea, [tabindex]:not([tabindex="-1"])',
      );
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (!first || !last) return;
      if (
        event.shiftKey &&
        (document.activeElement === first || document.activeElement === panelRef.current)
      ) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      previous?.focus();
    };
  }, []);

  async function openRoot(next: DataRoot, relative = "") {
    setRoot(next);
    setError(null);
    try {
      const page = await api.browseData(next.path, relative);
      setListing(page);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    }
  }

  const parent =
    listing && listing.relative ? listing.relative.split("/").slice(0, -1).join("/") : null;

  return (
    <div
      className="dialog-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        className="dialog dialog-data"
        role="dialog"
        aria-modal="true"
        aria-label="Выбор данных"
        tabIndex={-1}
        ref={panelRef}
      >
        <div className="dialog-head">
          Данные на сервере
          <IconButton className="ml-auto" label="Закрыть" onClick={onClose}>
            <Icon name="close" />
          </IconButton>
        </div>
        <div className="dialog-body">
          {loading ? <div className="empty-hint">Читаю смонтированные каталоги…</div> : null}
          {!loading && roots.length === 0 ? (
            <div className="notice notice-warn">
              <strong>Каталоги не настроены.</strong>
              <p>
                Смонтируйте данные в контейнер и задайте <code>LOOM_DATA_ROOTS</code> (например,
                <code>/data</code>). Большие FASTQ загружайте через <code>rsync</code> или
                <code>docker cp</code>, а не через браузер.
              </p>
            </div>
          ) : null}
          {roots.length > 0 ? (
            <>
              <div className="data-roots" role="tablist" aria-label="Корни данных">
                {roots.map((item) => (
                  <button
                    key={item.path}
                    type="button"
                    role="tab"
                    aria-selected={root?.path === item.path}
                    className="filter-chip"
                    data-active={root?.path === item.path}
                    onClick={() => void openRoot(item)}
                  >
                    {item.label}
                  </button>
                ))}
              </div>
              {error ? (
                <p className="form-error" role="alert">
                  {error}
                </p>
              ) : null}
              {listing ? (
                <div className="data-browser">
                  <div className="data-path mono" title={listing.path}>
                    {listing.path}
                  </div>
                  <div className="data-entries">
                    {parent !== null ? (
                      <button
                        type="button"
                        className="data-entry"
                        onClick={() => root && void openRoot(root, parent)}
                      >
                        <Icon name="chevron" size={14} className="rot180" />
                        <span>Наверх</span>
                      </button>
                    ) : null}
                    {listing.entries.map((entry) => (
                      <button
                        key={entry.path}
                        type="button"
                        className="data-entry"
                        onClick={() => root && void openRoot(root, entry.relative)}
                      >
                        <Icon name="folder" size={15} />
                        <span>{entry.name}</span>
                        <Icon name="chevronRight" size={13} />
                      </button>
                    ))}
                    {listing.entries.length === 0 && parent === null ? (
                      <div className="empty-hint">В этом каталоге нет подкаталогов.</div>
                    ) : null}
                  </div>
                </div>
              ) : null}
              <div className="dialog-actions">
                <Button variant="ghost" size="sm" onClick={onClose}>
                  Отмена
                </Button>
                <Button
                  variant="primary"
                  size="sm"
                  disabled={!listing}
                  onClick={() => {
                    if (listing) {
                      onSelect(listing.path);
                      onClose();
                    }
                  }}
                >
                  Выбрать этот каталог
                </Button>
              </div>
            </>
          ) : null}
        </div>
      </div>
    </div>
  );
}
