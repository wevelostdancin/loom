import { useEffect, useMemo, useRef, useState } from "react";

import { api } from "../api/client";
import type { BatchItem, BatchSummary, SessionStatus } from "../api/types";
import { Icon } from "../components/Icons";
import { formatRelative, plural, shortId, STATUS_LABEL, STATUS_TONE } from "../lib/format";
import { actions } from "../store/appStore";
import { Badge, badgeTone } from "../ui/Badge";
import { Button } from "../ui/Button";
import { EmptyState } from "../ui/EmptyState";
import { IconButton } from "../ui/IconButton";
import { PageHeader } from "../ui/PageHeader";

import "./BatchView.css";

/** Lifecycle order for the per-batch chips (mirrors the backend status enum). */
const LIFECYCLE: readonly SessionStatus[] = [
  "pending",
  "running",
  "waiting_hitl",
  "done",
  "failed",
  "refused",
  "cancelled",
];

const TERMINAL: readonly SessionStatus[] = ["done", "failed", "refused", "cancelled"];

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

function SkeletonRows() {
  return (
    <div className="bv-skeletons" aria-hidden="true">
      {[0, 1, 2].map((index) => (
        <div className="skeleton bv-skeleton-row" key={index} />
      ))}
    </div>
  );
}

export function BatchView({ onOpen }: { onOpen: (id: string) => void }) {
  const [yamlText, setYamlText] = useState("");
  const [sending, setSending] = useState(false);
  // A rejected create is shown under the form (ui-brief §5: inline, no toast).
  const [createError, setCreateError] = useState<string | null>(null);
  const yamlRef = useRef<HTMLTextAreaElement | null>(null);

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
      const result = await actions.batchCreate(yamlText);
      setCreateError(result.error);
      if (!result.batchId) return; // the inline error explains; keep the text
      setYamlText("");
      setBatchesReloadKey((key) => key + 1);
      setSelectedId(result.batchId);
    } finally {
      setSending(false);
    }
  };

  const cancelSelected = async () => {
    if (!selectedId || cancelling) return;
    const confirmed = window.confirm(
      `Отменить незавершённые анализы партии ${shortId(selectedId)}? Завершённые анализы останутся без изменений.`,
    );
    if (!confirmed) return;
    setCancelling(true);
    setItemsError(null);
    try {
      const result = await api.cancelBatch(selectedId);
      actions.toast(
        result.cancelled > 0
          ? `Отменено анализов: ${result.cancelled}`
          : "Незавершённых анализов не осталось",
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

  const focusCreate = () => {
    yamlRef.current?.focus();
  };

  const cancelDisabled = itemsLoading || cancelling || activeItems === 0;
  const cancelTitle = itemsLoading
    ? "Дождитесь загрузки списка анализов"
    : activeItems === 0
      ? "Все анализы партии уже завершены"
      : "Отменить анализы в очередях и выполнении";

  return (
    <div className="content-wide bv">
      <PageHeader
        title="Партии"
        description={
          <>
            Вставьте несколько документов <code>analysis.yaml</code> — Loom создаст по анализу на
            каждый документ и запустит их одной партией. Документы разделяются строкой{" "}
            <code>---</code>. Пайплайны требуют запиненного <code>reference</code> в{" "}
            <code>references/registry.yaml</code>.
          </>
        }
      />

      <section className="panel" aria-labelledby="batch-create-title">
        <div className="panel-head">
          <h2 className="bv-panel-title" id="batch-create-title">
            Новая партия
          </h2>
          <span className="bv-doc-count" aria-live="polite">
            {documents.length} {plural(documents.length, "документ", "документа", "документов")}
          </span>
        </div>
        <div className="panel-body">
          <div className="field bv-field">
            <label htmlFor="batch-yaml">Документы analysis.yaml</label>
            <textarea
              id="batch-yaml"
              ref={yamlRef}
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
                    "анализ",
                    "анализа",
                    "анализов",
                  )}.`}
            </span>
            <Button
              variant="primary"
              onClick={() => void createBatch()}
              disabled={sending || documents.length === 0}
            >
              {sending ? "Создаю…" : "Создать партию"}
            </Button>
          </div>
          {createError ? (
            <p className="form-error" role="alert">
              {createError}
            </p>
          ) : null}
        </div>
      </section>

      <section className="panel" aria-labelledby="batch-list-title">
        <div className="panel-head">
          <h2 className="bv-panel-title" id="batch-list-title">
            Последние партии
          </h2>
          <Badge>{batches.length}</Badge>
          <span className="bv-spacer" />
          <IconButton
            label="Обновить список партий"
            size="sm"
            spinning={batchesLoading}
            onClick={() => setBatchesReloadKey((key) => key + 1)}
            disabled={batchesLoading}
          >
            <Icon name="refresh" size={15} />
          </IconButton>
        </div>
        <div className="panel-body bv-list-body" aria-busy={batchesLoading}>
          {batchesLoading && batches.length === 0 ? (
            <SkeletonRows />
          ) : batchesError ? (
            <EmptyState
              compact
              tone="error"
              icon={<Icon name="alert" size={18} />}
              title="Не удалось загрузить партии"
              description={batchesError}
              action={
                <Button size="sm" onClick={() => setBatchesReloadKey((key) => key + 1)}>
                  Повторить
                </Button>
              }
            />
          ) : batches.length === 0 ? (
            <EmptyState
              compact
              icon={<Icon name="batch" size={20} />}
              title="Партий пока нет"
              description="Создайте первую партию из документов analysis.yaml."
              action={
                <Button size="sm" onClick={focusCreate}>
                  Создать партию
                </Button>
              }
            />
          ) : (
            <div className="bv-batches">
              {batches.map((batch) => {
                const isSelected = batch.batch_id === selectedId;
                return (
                  <button
                    key={batch.batch_id}
                    type="button"
                    className="bv-batch"
                    aria-pressed={isSelected}
                    onClick={() => setSelectedId(batch.batch_id)}
                  >
                    <span className="bv-batch-main">
                      <span className="mono bv-batch-id">{shortId(batch.batch_id)}</span>
                      <span className="bv-batch-meta">
                        {batch.total} {plural(batch.total, "анализ", "анализа", "анализов")}
                        {batch.created_at ? ` · ${formatRelative(batch.created_at)}` : ""}
                      </span>
                    </span>
                    <span className="bv-chips">
                      {LIFECYCLE.map((status) => {
                        const count = batch.counts[status] ?? 0;
                        if (count === 0) return null;
                        return (
                          <Badge key={status} tone={badgeTone(STATUS_TONE[status])}>
                            {STATUS_LABEL[status]} {count}
                          </Badge>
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
            <h2 className="bv-panel-title" id="batch-items-title">
              Анализы партии <span className="mono bv-detail-id">{shortId(selectedId)}</span>
            </h2>
            <Badge>{selected?.total ?? items.length}</Badge>
            <span className="bv-spacer" />
            <Button
              variant="danger"
              size="sm"
              onClick={() => void cancelSelected()}
              disabled={cancelDisabled}
              title={cancelTitle}
            >
              {cancelling ? "Отменяю…" : "Отменить незавершённые"}
            </Button>
          </div>
          <div className="panel-body" aria-busy={itemsLoading}>
            {itemsLoading ? (
              <SkeletonRows />
            ) : itemsError ? (
              <EmptyState
                compact
                tone="error"
                icon={<Icon name="alert" size={18} />}
                title="Не удалось загрузить анализы"
                description={itemsError}
                action={
                  <Button size="sm" onClick={() => setItemsReloadKey((key) => key + 1)}>
                    Повторить
                  </Button>
                }
              />
            ) : items.length === 0 ? (
              <EmptyState
                compact
                title="В партии нет анализов"
                description="Возможно, партия была очищена."
              />
            ) : (
              <ul className="bv-items">
                {items.map((item) => (
                  <li className="bv-item" key={item.session_id}>
                    <span className="mono bv-item-id" title={item.session_id}>
                      {shortId(item.session_id)}
                    </span>
                    <Badge tone={badgeTone(STATUS_TONE[item.status])}>
                      {STATUS_LABEL[item.status]}
                    </Badge>
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => onOpen(item.session_id)}
                      aria-label={`Открыть анализ ${shortId(item.session_id)}`}
                    >
                      Открыть
                    </Button>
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
