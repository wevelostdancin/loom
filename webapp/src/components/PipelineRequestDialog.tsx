import { useEffect, useMemo, useRef, useState } from "react";

import { api } from "../api/client";
import type { PipelineCatalogEntry, PipelineRequestResult, PipelineSummary } from "../api/types";
import { Icon } from "./Icons";
import { Button } from "../ui/Button";

const ANALYSIS_TYPES = [
  "rnaseq_de",
  "variant_calling",
  "metagenomics_16s",
  "metagenomics_assembly",
  "qc_assessment",
  "data_retrieval",
  "scrnaseq",
  "epigenomics",
  "gwas",
] as const;

const CHECK_LABELS: Record<string, string> = {
  catalog: "Каталог nf-core",
  revision: "Версия",
  containers: "Контейнеры",
};

const CHECK_VALUES: Record<string, string> = {
  found: "найден",
  not_found: "не найден локально",
  pinned: "закреплена",
  "nf-core-managed": "объявлены nf-core",
};

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** Request a non-core nf-core pipeline; creates a non-selectable draft. */
export function PipelineRequestDialog({
  onClose,
  onCreated,
}: {
  onClose: () => void;
  onCreated: (entry: PipelineSummary) => void;
}) {
  const [catalog, setCatalog] = useState<PipelineCatalogEntry[]>([]);
  const [name, setName] = useState("");
  const [revision, setRevision] = useState("");
  const [analysisType, setAnalysisType] = useState("");
  const [organisms, setOrganisms] = useState("");
  const [description, setDescription] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<PipelineRequestResult | null>(null);
  const panelRef = useRef<HTMLDivElement | null>(null);
  const nameRef = useRef<HTMLInputElement | null>(null);
  const closeRef = useRef(onClose);
  closeRef.current = onClose;

  useEffect(() => {
    void api
      .pipelineCatalog()
      .then((response) => setCatalog(response.entries))
      .catch(() => setCatalog([]));
  }, []);

  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    nameRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.isComposing) return;
      if (event.key === "Escape") {
        event.stopPropagation();
        closeRef.current();
        return;
      }
      if (event.key !== "Tab" || !panelRef.current) return;
      const items = panelRef.current.querySelectorAll<HTMLElement>(
        'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])',
      );
      const first = items[0];
      const last = items[items.length - 1];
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

  const suggestions = useMemo(() => {
    const needle = name.trim().toLowerCase();
    if (!needle) return catalog.slice(0, 4);
    return catalog
      .filter(
        (entry) =>
          entry.slug.includes(needle) ||
          entry.name.toLowerCase().includes(needle) ||
          entry.description.toLowerCase().includes(needle),
      )
      .slice(0, 4);
  }, [catalog, name]);

  const choose = (entry: PipelineCatalogEntry) => {
    setName(entry.name);
    setRevision(entry.latest_version);
    setAnalysisType(entry.analysis_type);
    setDescription(entry.description);
    setError(null);
  };

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      const response = await api.requestPipeline({
        name: name.trim(),
        revision: revision.trim() || undefined,
        analysis_type: analysisType || undefined,
        description: description.trim() || undefined,
        organism_scope: organisms
          .split(",")
          .map((item) => item.trim())
          .filter(Boolean),
      });
      setResult(response);
      onCreated(response.entry);
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      className="dialog-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        ref={panelRef}
        className="dialog dialog-pipeline-request"
        role="dialog"
        aria-modal="true"
        aria-labelledby="pipeline-request-title"
        tabIndex={-1}
      >
        <div className="dialog-head">
          <span id="pipeline-request-title">Запросить пайплайн</span>
          <button type="button" className="icon-btn ml-auto" onClick={onClose} aria-label="Закрыть">
            <Icon name="close" />
          </button>
        </div>

        <div className="dialog-body">
          {result ? (
            <>
              <p className="prd-result-title">
                Черновик <code className="mono">{result.entry.name}</code> создан.
              </p>
              <p className="prd-help">
                Он не виден селектору и не может запускаться. Проверьте параметры, thresholds и
                expected_outputs в <code>pipeline.yaml</code>, затем утвердите черновик в реестре.
              </p>
              <dl className="prd-checks">
                {Object.entries(result.checks).map(([key, value]) => (
                  <div key={key}>
                    <dt>{CHECK_LABELS[key] ?? key}</dt>
                    <dd>{CHECK_VALUES[value] ?? value}</dd>
                  </div>
                ))}
              </dl>
              {result.warnings.length > 0 ? (
                <ul className="prd-warnings">
                  {result.warnings.map((warning) => (
                    <li key={warning}>{warning}</li>
                  ))}
                </ul>
              ) : null}
              <div className="dialog-actions">
                <Button variant="primary" onClick={onClose}>
                  Готово
                </Button>
              </div>
            </>
          ) : (
            <form
              onSubmit={(event) => {
                event.preventDefault();
                void submit();
              }}
            >
              <div className="field">
                <label htmlFor="pipeline-request-name">Имя пайплайна nf-core</label>
                <input
                  ref={nameRef}
                  id="pipeline-request-name"
                  value={name}
                  onChange={(event) => setName(event.target.value)}
                  placeholder="nf-core/chipseq"
                  autoComplete="off"
                  spellCheck={false}
                  required
                />
              </div>

              {suggestions.length > 0 ? (
                <div className="prd-suggestions" aria-label="Подсказки каталога">
                  {suggestions.map((entry) => (
                    <button
                      key={entry.slug}
                      type="button"
                      className="prd-suggestion"
                      onClick={() => choose(entry)}
                    >
                      <span className="mono">{entry.name}</span>
                      <span className="prd-suggestion-meta">
                        v{entry.latest_version} · {entry.analysis_type}
                      </span>
                    </button>
                  ))}
                </div>
              ) : null}

              <div className="field">
                <label htmlFor="pipeline-request-revision">Запиненная версия</label>
                <input
                  id="pipeline-request-revision"
                  value={revision}
                  onChange={(event) => setRevision(event.target.value)}
                  placeholder="например 2.0.0"
                  autoComplete="off"
                  spellCheck={false}
                />
                <span className="prd-help">
                  «latest», «main» и «dev» не принимаются: черновик должен быть воспроизводимым.
                </span>
              </div>

              <div className="field">
                <label htmlFor="pipeline-request-type">Тип анализа</label>
                <select
                  id="pipeline-request-type"
                  value={analysisType}
                  onChange={(event) => setAnalysisType(event.target.value)}
                >
                  <option value="">Определить по каталогу</option>
                  {ANALYSIS_TYPES.map((value) => (
                    <option key={value} value={value}>
                      {value}
                    </option>
                  ))}
                </select>
              </div>

              <div className="field">
                <label htmlFor="pipeline-request-organisms">Организмы</label>
                <input
                  id="pipeline-request-organisms"
                  value={organisms}
                  onChange={(event) => setOrganisms(event.target.value)}
                  placeholder="Oryza_sativa, Triticum_aestivum"
                  autoComplete="off"
                />
                <span className="prd-help">
                  Через запятую. Укажите, если нужен вариант того же nf-core пайплайна для другого
                  организма; пустое поле — organism-agnostic.
                </span>
              </div>

              <div className="field">
                <label htmlFor="pipeline-request-description">Описание</label>
                <input
                  id="pipeline-request-description"
                  value={description}
                  onChange={(event) => setDescription(event.target.value)}
                  placeholder="Одна строка: что считает пайплайн"
                  autoComplete="off"
                />
              </div>

              {error ? (
                <p className="form-error" role="alert">
                  {error}
                </p>
              ) : null}

              <div className="dialog-actions">
                <Button onClick={onClose} disabled={busy}>
                  Отмена
                </Button>
                <Button type="submit" variant="primary" disabled={busy || !name.trim()}>
                  {busy ? "Создаю черновик…" : "Создать черновик"}
                </Button>
              </div>
            </form>
          )}
        </div>
      </div>
    </div>
  );
}
