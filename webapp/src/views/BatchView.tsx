import { useEffect, useMemo, useState } from "react";

import { api } from "../api/client";
import type { BatchItem, BatchSummary, SessionStatus } from "../api/types";
import { Icon } from "../components/Icons";
import { formatRelative, plural, shortId, STATUS_LABEL, STATUS_TONE } from "../lib/format";
import { actions } from "../store/appStore";

import "./BatchView.css";

/** Lifecycle order for the per-batch chips (mirrors the backend status enum). */
const LIFECYCLE: readonly SessionStatus[] = [
  "pending",
  "running",
  "waiting_hitl",
  "done",
  "failed",
  "cancelled",
];

const TERMINAL: readonly SessionStatus[] = ["done", "failed", "cancelled"];

const PLACEHOLDER = `schema_version: 1
pipeline: rnaseq-de-rice
session: rice-batch-1
inputs:
  samplesheet: /data/samples.csv
  fastq_dir: /data/fastq
parameters:
  contrast: salt_vs_control

---
schema_version: 1
pipeline: ampliseq-16s-soil
session: soil-batch-1
inputs:
  fastq_dir: /data/16s
parameters:
  min_len: 200
  max_len: 280`;

/** Same split rule as `actions.batchCreate`, so the counter never lies. */
function splitDocuments(text: string): string[] {
  return text
    .split(/^---$/m)
    .map((chunk) => chunk.trim())
    .filter(Boolean);
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function InlineError({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <div className="bv-error" role="alert">
      <Icon name="alert" size={15} />
      <span className="bv-error-text">{message}</span>
      <button type="button" className="btn btn-sm" onClick={onRetry}>
        Повторить
      </button>
    </div>
  );
}

export function BatchView({ onOpen }: { onOpen: (id: string) => void }) {
  const [yamlText, setYamlText] = useState("");
  const [sending, setSending] = useState(false);

  const [batches, setBatches] = useState<BatchSummary[]>([]);
  const [batchesLoading, setBatchesLoading] = useState(true);
  const [batchesError, setBatchesError] = useState<string | null>(null);
  const [batchesReloadKey, setBatchesReloadKey] = useState(0);

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [items, setItems] = useState<BatchItem[]>([]);
  const [itemsLoading, setItemsLoading] = useState(false);
  const [itemsError, setItemsError] = useState<string | null>(null);
  const [itemsReloadKey, setItemsReloadKey] = useState(0);
  const [cancelling, setCancelling] = useState(false);

  const documents = useMemo(() => splitDocuments(yamlText), [yamlText]);
  const selected = useMemo(
    () => batches.find((batch) => batch.batch_id === selectedId) ?? null,
    [batches, selectedId],
  );
  const activeItems = useMemo(
    () => items.filter((item) => !TERMINAL.includes(item.status)).length,
    [items],
  );

  useEffect(() => {
    let active = true;
    setBatchesLoading(true);
    setBatchesError(null);
    void (async () => {
      try {
        const response = await api.batches(30);
        if (!active) return;
        setBatches(response.items);
      } catch (error) {
        if (active) setBatchesError(errorMessage(error));
      } finally {
        if (active) setBatchesLoading(false);
      }
    })();
    return () => {
      active = false;
    };
  }, [batchesReloadKey]);

  useEffect(() => {
    let active = true;
    setItems([]);
    setItemsError(null);
    if (!selectedId) {
      setItemsLoading(false);
      return () => {
        active = false;
      };
    }
    setItemsLoading(true);
    void (async () => {
      try {
        const response = await api.batchItems(selectedId);
        if (!active) return;
        setItems(response.items);
      } catch (error) {
        if (active) setItemsError(errorMessage(error));
      } finally {
        if (active) setItemsLoading(false);
      }
    })();
    return () => {
      active = false;
    };
  }, [selectedId, itemsReloadKey]);

  const createBatch = async () => {
    if (sending || documents.length === 0) return;
    setSending(true);
    try {
      const created = await actions.batchCreate(yamlText);
      if (!created) return; // toast already explains the failure; keep the text
      setYamlText("");
      setBatchesReloadKey((key) => key + 1);
      setSelectedId(created);
    } finally {
      setSending(false);
    }
  };

  const cancelSelected = async () => {
    if (!selectedId || cancelling) return;
    const confirmed = window.confirm(
      `Отменить незавершённые сессии партии ${shortId(selectedId)}? Завершённые сессии останутся без изменений.`,
    );
    if (!confirmed) return;
    setCancelling(true);
    setItemsError(null);
    try {
      const result = await api.cancelBatch(selectedId);
      actions.toast(
        result.cancelled > 0
          ? `Отменено сессий: ${result.cancelled}`
          : "Незавершённых сессий не осталось",
        result.cancelled > 0 ? "success" : "info",
      );
      setItemsReloadKey((key) => key + 1);
      setBatchesReloadKey((key) => key + 1);
    } catch (error) {
      const message = errorMessage(error);
      setItemsError(message);
      actions.toast(message, "error");
    } finally {
      setCancelling(false);
    }
  };

  const cancelDisabled = itemsLoading || cancelling || activeItems === 0;
  const cancelTitle = itemsLoading
    ? "Дождитесь загрузки списка сессий"
    : activeItems === 0
      ? "Все сессии партии уже завершены"
      : "Отменить сессии в очередях и выполнении";

  return (
    <div className="content-wide bv">
      <header className="bv-head">
        <h2 className="bv-title">Батч</h2>
        <p className="bv-sub">
          Вставьте несколько документов <code>analysis.yaml</code> — Loom создаст по сессии на
          каждый документ и запустит их одной партией. Документы разделяются строкой{" "}
          <code>---</code>. Пайплайны требуют запиненного <code>reference</code> в{" "}
          <code>references/registry.yaml</code>.
        </p>
      </header>

      <section className="panel" aria-labelledby="batch-create-title">
        <div className="panel-head">
          <span id="batch-create-title">Новая партия</span>
          <span className="bv-doc-count" aria-live="polite">
            {documents.length} {plural(documents.length, "документ", "документа", "документов")}
          </span>
        </div>
        <div className="panel-body">
          <div className="field bv-field">
            <label htmlFor="batch-yaml">Документы analysis.yaml</label>
            <textarea
              id="batch-yaml"
              className="bv-textarea"
              value={yamlText}
              onChange={(event) => setYamlText(event.target.value)}
              placeholder={PLACEHOLDER}
              spellCheck={false}
              aria-describedby="batch-yaml-hint"
            />
          </div>
          <div className="bv-create-foot">
            <span
              id="batch-yaml-hint"
              className="bv-hint"
              data-empty={documents.length === 0 ? "true" : undefined}
            >
              {documents.length === 0
                ? "Вставьте свой analysis.yaml — пример показан в подсказке."
                : `Будет создано ${documents.length} ${plural(
                    documents.length,
                    "сессия",
                    "сессии",
                    "сессий",
                  )}.`}
            </span>
            <button
              type="button"
              className="btn btn-primary"
              onClick={() => void createBatch()}
              disabled={sending || documents.length === 0}
            >
              {sending ? "Создаю…" : "Создать партию"}
            </button>
          </div>
        </div>
      </section>

      <section className="panel" aria-labelledby="batch-list-title">
        <div className="panel-head">
          <span id="batch-list-title">Последние партии</span>
          <span className="bv-count">{batches.length}</span>
          <span className="bv-spacer" />
          <button
            type="button"
            className="icon-btn"
            aria-label="Обновить список партий"
            title="Обновить"
            onClick={() => setBatchesReloadKey((key) => key + 1)}
            disabled={batchesLoading}
          >
            <Icon name="refresh" size={15} className={batchesLoading ? "bv-spin" : undefined} />
          </button>
        </div>
        <div className="panel-body bv-list-body" aria-busy={batchesLoading}>
          {batchesLoading && batches.length === 0 ? (
            <div className="bv-skeletons" aria-hidden="true">
              {[0, 1, 2].map((index) => (
                <div className="skeleton bv-skeleton-row" key={index} />
              ))}
            </div>
          ) : batchesError ? (
            <InlineError
              message={batchesError}
              onRetry={() => setBatchesReloadKey((key) => key + 1)}
            />
          ) : batches.length === 0 ? (
            <div className="bv-empty">
              <Icon name="batch" size={20} />
              <div>
                <div className="bv-empty-title">Партий пока нет</div>
                <div>Создайте первую партию из документов analysis.yaml.</div>
              </div>
            </div>
          ) : (
            <div className="bv-batches">
              {batches.map((batch) => {
                const isSelected = batch.batch_id === selectedId;
                return (
                  <button
                    key={batch.batch_id}
                    type="button"
                    className="bv-batch"
                    data-active={isSelected ? "true" : undefined}
                    aria-pressed={isSelected}
                    onClick={() => setSelectedId(batch.batch_id)}
                  >
                    <span className="bv-batch-main">
                      <span className="mono bv-batch-id">{shortId(batch.batch_id)}</span>
                      <span className="bv-batch-meta">
                        {batch.total} {plural(batch.total, "сессия", "сессии", "сессий")}
                        {batch.created_at ? ` · ${formatRelative(batch.created_at)}` : ""}
                      </span>
                    </span>
                    <span className="bv-chips">
                      {LIFECYCLE.map((status) => {
                        const count = batch.counts[status] ?? 0;
                        if (count === 0) return null;
                        return (
                          <span key={status} className="chip" data-tone={STATUS_TONE[status]}>
                            {STATUS_LABEL[status]} {count}
                          </span>
                        );
                      })}
                    </span>
                    <Icon name="chevron" size={14} className="bv-chevron" />
                  </button>
                );
              })}
            </div>
          )}
        </div>
      </section>

      {selectedId ? (
        <section className="panel" aria-labelledby="batch-items-title">
          <div className="panel-head">
            <span id="batch-items-title">
              Сессии партии <span className="mono bv-detail-id">{shortId(selectedId)}</span>
            </span>
            <span className="bv-count">{selected?.total ?? items.length}</span>
            <span className="bv-spacer" />
            <button
              type="button"
              className="btn btn-danger btn-sm"
              onClick={() => void cancelSelected()}
              disabled={cancelDisabled}
              title={cancelTitle}
            >
              {cancelling ? "Отменяю…" : "Отменить незавершённые"}
            </button>
          </div>
          <div className="panel-body" aria-busy={itemsLoading}>
            {itemsLoading ? (
              <div className="bv-skeletons" aria-hidden="true">
                {[0, 1, 2].map((index) => (
                  <div className="skeleton bv-skeleton-row" key={index} />
                ))}
              </div>
            ) : itemsError ? (
              <InlineError
                message={itemsError}
                onRetry={() => setItemsReloadKey((key) => key + 1)}
              />
            ) : items.length === 0 ? (
              <div className="bv-empty bv-empty-sm">
                <div>
                  <div className="bv-empty-title">В партии нет сессий</div>
                  <div>Возможно, партия была очищена.</div>
                </div>
              </div>
            ) : (
              <ul className="bv-items">
                {items.map((item) => (
                  <li className="bv-item" key={item.session_id}>
                    <span className="mono bv-item-id" title={item.session_id}>
                      {shortId(item.session_id)}
                    </span>
                    <span className="chip" data-tone={STATUS_TONE[item.status]}>
                      {STATUS_LABEL[item.status]}
                    </span>
                    <button
                      type="button"
                      className="bv-open"
                      onClick={() => onOpen(item.session_id)}
                      aria-label={`Открыть сессию ${shortId(item.session_id)}`}
                    >
                      открыть
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </section>
      ) : null}
    </div>
  );
}
