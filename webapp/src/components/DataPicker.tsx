import { useEffect, useState } from "react";

import { api } from "../api/client";
import type { DataListing, DataRoot } from "../api/types";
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

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !event.isComposing) onClose();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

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
    listing && listing.relative
      ? listing.relative.split("/").slice(0, -1).join("/")
      : null;

  return (
    <div
      className="dialog-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div className="dialog dialog-data" role="dialog" aria-modal="true" aria-label="Выбор данных">
        <div className="dialog-head">
          Данные на сервере
          <button type="button" className="icon-btn ml-auto" onClick={onClose} aria-label="Закрыть">
            <Icon name="close" />
          </button>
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
                <button type="button" className="btn btn-ghost btn-sm" onClick={onClose}>
                  Отмена
                </button>
                <button
                  type="button"
                  className="btn btn-primary btn-sm"
                  disabled={!listing}
                  onClick={() => {
                    if (listing) {
                      onSelect(listing.path);
                      onClose();
                    }
                  }}
                >
                  Выбрать этот каталог
                </button>
              </div>
            </>
          ) : null}
        </div>
      </div>
    </div>
  );
}
