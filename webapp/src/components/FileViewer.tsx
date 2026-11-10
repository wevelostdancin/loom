import { useEffect, useId, useMemo, useRef, useState } from "react";

import { api, uploadUrl } from "../api/client";
import type { PreviewResponse, PreviewStructure, UploadKind } from "../api/types";
import { formatBytes, plural } from "../lib/format";
import { buttonClassName } from "../ui/Button";
import { Icon } from "./Icons";

import "./FileViewer.css";

/** Russian names of the preview kinds, shared with the files list. */
export const UPLOAD_KIND_LABEL: Record<UploadKind, string> = {
  table: "таблица",
  vcf: "VCF",
  structure: "структура",
  fasta: "FASTA",
  text: "текст",
  binary: "двоичный",
};

/** What the dialog is doing: the fetch, its failure, or the payload. */
export type PreviewState =
  | { status: "loading" }
  | { status: "error"; error: string }
  | { status: "ready"; preview: PreviewResponse };

const VIEW = 100;
const PAD = 4;
/** A 20000-point `d` string is a megabyte of markup: draw a decimated path. */
const MAX_PATH_POINTS = 2000;
/** Above this the dots would be the heavy part, the path carries the shape. */
const MAX_DOTS = 800;
const TILT_X = (22 * Math.PI) / 180;
const TILT_Y = (-32 * Math.PI) / 180;

export interface StructureGeometry {
  /** Polyline through consecutive points, in the 0..100 viewBox. */
  path: string;
  /** Atom dots, empty when the structure is too large to draw one per atom. */
  dots: { x: number; y: number }[];
  viewBox: string;
}

/**
 * Deterministic orthographic projection of the server's `points`.
 *
 * A fixed rotation about Y then X, then a fit into a 0..100 square: the same
 * coordinates always draw the same picture, on every device and every render.
 */
export function projectStructure(points: readonly number[][]): StructureGeometry | null {
  if (points.length === 0) return null;
  const cosX = Math.cos(TILT_X);
  const sinX = Math.sin(TILT_X);
  const cosY = Math.cos(TILT_Y);
  const sinY = Math.sin(TILT_Y);
  const projected: { x: number; y: number }[] = [];
  for (const point of points) {
    const x = point[0] ?? 0;
    const y = point[1] ?? 0;
    const z = point[2] ?? 0;
    const x1 = x * cosY + z * sinY;
    const z1 = -x * sinY + z * cosY;
    projected.push({ x: x1, y: y * cosX - z1 * sinX });
  }
  let minX = Number.POSITIVE_INFINITY;
  let maxX = Number.NEGATIVE_INFINITY;
  let minY = Number.POSITIVE_INFINITY;
  let maxY = Number.NEGATIVE_INFINITY;
  for (const point of projected) {
    if (point.x < minX) minX = point.x;
    if (point.x > maxX) maxX = point.x;
    if (point.y < minY) minY = point.y;
    if (point.y > maxY) maxY = point.y;
  }
  const spanX = maxX - minX || 1;
  const spanY = maxY - minY || 1;
  const scale = (VIEW - PAD * 2) / Math.max(spanX, spanY);
  const offsetX = (VIEW - spanX * scale) / 2;
  const offsetY = (VIEW - spanY * scale) / 2;
  const round = (value: number) => Number(value.toFixed(2));
  const placed = projected.map((point) => ({
    x: round(offsetX + (point.x - minX) * scale),
    // SVG grows downwards, the structure does not.
    y: round(offsetY + (maxY - point.y) * scale),
  }));
  const step = Math.max(1, Math.ceil(placed.length / MAX_PATH_POINTS));
  const path: string[] = [];
  for (let index = 0; index < placed.length; index += step) {
    const point = placed[index];
    if (!point) continue;
    path.push(`${path.length === 0 ? "M" : "L"}${point.x} ${point.y}`);
  }
  // The last atom is part of the shape even when the step skipped it.
  const last = placed[placed.length - 1];
  if (last && path.length > 0 && !path[path.length - 1]?.endsWith(`${last.x} ${last.y}`)) {
    path.push(`L${last.x} ${last.y}`);
  }
  return {
    path: path.join(" "),
    dots: placed.length <= MAX_DOTS ? placed : [],
    viewBox: `0 0 ${VIEW} ${VIEW}`,
  };
}

function EmptyNote({ children }: { children: string }) {
  return <p className="viewer-empty">{children}</p>;
}

/** A scrollable table with a sticky header: the shape of every tabular file. */
function PreviewTable({ columns, rows }: { columns: string[]; rows: string[][] }) {
  if (columns.length === 0) {
    return <EmptyNote>Сервер не вернул колонки таблицы.</EmptyNote>;
  }
  return (
    <>
      <div className="viewer-table-wrap">
        <table className="viewer-table mono">
          <thead>
            <tr>
              {columns.map((column, index) => (
                <th key={`${column}-${index}`} scope="col">
                  {column}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, rowIndex) => (
              <tr key={rowIndex}>
                {columns.map((_, columnIndex) => (
                  <td key={columnIndex}>{row[columnIndex] ?? ""}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {rows.length === 0 ? <EmptyNote>Строк для показа нет.</EmptyNote> : null}
    </>
  );
}

function StructureView({ structure, name }: { structure: PreviewStructure; name: string }) {
  const geometry = useMemo(() => projectStructure(structure.points), [structure.points]);
  const chains = structure.chains.length > 0 ? structure.chains.join(", ") : "—";
  return (
    <div className="viewer-structure">
      <p className="viewer-structure-meta">
        <span className="mono">{structure.format.toUpperCase()}</span>
        <span>
          {structure.atoms} {plural(structure.atoms, "атом", "атома", "атомов")}
        </span>
        <span>
          {structure.residues} {plural(structure.residues, "остаток", "остатка", "остатков")}
        </span>
        <span>цепи: {chains}</span>
      </p>
      {geometry ? (
        <svg
          className="viewer-structure-svg"
          viewBox={geometry.viewBox}
          role="img"
          aria-label={`Структура ${name}: ${structure.atoms} атомов, цепи ${chains}`}
        >
          {geometry.dots.map((point, index) => (
            <circle key={index} cx={point.x} cy={point.y} r={0.7} />
          ))}
          <path d={geometry.path} fill="none" strokeWidth={0.5} />
        </svg>
      ) : (
        <EmptyNote>В файле нет координат атомов для отрисовки.</EmptyNote>
      )}
      {structure.sequence ? <pre className="viewer-text mono">{structure.sequence}</pre> : null}
    </div>
  );
}

function FastaView({
  records,
}: {
  records: { id: string; description: string; length: number; sequence_head: string }[];
}) {
  if (records.length === 0) return <EmptyNote>Записей FASTA нет.</EmptyNote>;
  return (
    <ul className="viewer-fasta">
      {records.map((record, index) => (
        <li className="viewer-fasta-record" key={`${record.id}-${index}`}>
          <div className="viewer-fasta-head">
            <span className="viewer-fasta-id mono">&gt;{record.id}</span>
            <span className="viewer-fasta-length mono">
              {record.length} {plural(record.length, "позиция", "позиции", "позиций")}
            </span>
          </div>
          {record.description ? <p className="viewer-fasta-desc">{record.description}</p> : null}
          {record.sequence_head ? (
            <pre className="viewer-fasta-seq mono">{record.sequence_head}</pre>
          ) : null}
        </li>
      ))}
    </ul>
  );
}

/**
 * The preview body, as a pure function of the fetch state.
 *
 * Split from the dialog on purpose: every kind, the loading note and the error
 * are rendered without a network call, which is what the tests exercise.
 */
export function FileViewerContent({
  state,
  sessionId,
  name,
}: {
  state: PreviewState;
  sessionId: string;
  name: string;
}) {
  if (state.status === "loading") {
    return (
      <p className="viewer-state" role="status">
        <span className="viewer-spinner" aria-hidden="true" />
        Читаю файл…
      </p>
    );
  }
  if (state.status === "error") {
    return (
      <div className="viewer-state" data-tone="error" role="alert">
        <Icon name="alert" size={16} />
        <div>
          <p className="viewer-state-title">Не удалось открыть предпросмотр</p>
          <p className="viewer-state-text">{state.error}</p>
          <a
            className={buttonClassName({ variant: "ghost", size: "sm" })}
            href={uploadUrl(sessionId, name)}
            download={name}
          >
            <Icon name="download" size={14} /> Скачать файл
          </a>
        </div>
      </div>
    );
  }

  const preview = state.preview;
  return (
    <div className="viewer-preview">
      <p className="viewer-meta">
        <span>{UPLOAD_KIND_LABEL[preview.kind]}</span>
        <span className="mono">{formatBytes(preview.size)}</span>
        {preview.truncated ? <span>показано частично</span> : null}
      </p>
      {preview.note ? <p className="viewer-note">{preview.note}</p> : null}
      {preview.kind === "table" ? (
        preview.table ? (
          <PreviewTable columns={preview.table.columns} rows={preview.table.rows} />
        ) : (
          <EmptyNote>Сервер не вернул данные таблицы.</EmptyNote>
        )
      ) : null}
      {preview.kind === "vcf" ? (
        preview.vcf ? (
          <div className="viewer-vcf">
            {preview.vcf.meta.length > 0 ? (
              <pre className="viewer-vcf-meta mono">{preview.vcf.meta.join("\n")}</pre>
            ) : null}
            <PreviewTable columns={preview.vcf.columns} rows={preview.vcf.rows} />
          </div>
        ) : (
          <EmptyNote>Сервер не вернул данные VCF.</EmptyNote>
        )
      ) : null}
      {preview.kind === "structure" ? (
        preview.structure ? (
          <StructureView structure={preview.structure} name={preview.name} />
        ) : (
          <EmptyNote>Сервер не вернул координаты структуры.</EmptyNote>
        )
      ) : null}
      {preview.kind === "fasta" ? (
        preview.fasta ? (
          <FastaView records={preview.fasta.records} />
        ) : (
          <EmptyNote>Сервер не вернул записи FASTA.</EmptyNote>
        )
      ) : null}
      {preview.kind === "text" ? (
        preview.text ? (
          <pre className="viewer-text mono">{preview.text.content}</pre>
        ) : (
          <EmptyNote>Сервер не вернул текст файла.</EmptyNote>
        )
      ) : null}
      {preview.kind === "binary" ? (
        <div className="viewer-binary">
          <EmptyNote>{preview.note ?? "Это двоичный файл: предпросмотр недоступен."}</EmptyNote>
          <a
            className={buttonClassName({ variant: "secondary", size: "sm" })}
            href={uploadUrl(sessionId, name)}
            download={name}
          >
            <Icon name="download" size={14} /> Скачать файл
          </a>
        </div>
      ) : null}
    </div>
  );
}

/**
 * The modal viewer of one uploaded file (spec §B).
 *
 * Focus moves into the dialog and comes back to the trigger on close; Escape
 * and a backdrop click close it. The fetch is per open, so a renamed or
 * replaced file is read again rather than shown from a stale payload.
 */
export function FileViewer({
  sessionId,
  name,
  onClose,
}: {
  sessionId: string;
  name: string;
  onClose: () => void;
}) {
  const [state, setState] = useState<PreviewState>({ status: "loading" });
  const panelRef = useRef<HTMLDivElement | null>(null);
  const titleId = useId();
  const closeHandler = useRef(onClose);
  closeHandler.current = onClose;

  useEffect(() => {
    let cancelled = false;
    setState({ status: "loading" });
    api
      .previewUpload(sessionId, name)
      .then((preview) => {
        if (!cancelled) setState({ status: "ready", preview });
      })
      .catch((reason: unknown) => {
        if (cancelled) return;
        setState({
          status: "error",
          error: reason instanceof Error ? reason.message : "не удалось прочитать файл",
        });
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, name]);

  useEffect(() => {
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    panelRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.stopPropagation();
      closeHandler.current();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      previous?.focus();
    };
  }, []);

  return (
    <div
      className="viewer-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        ref={panelRef}
        className="viewer"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
      >
        <div className="viewer-head">
          <Icon name="report" size={16} />
          <h2 className="viewer-title" id={titleId} title={name}>
            {name}
          </h2>
          <a
            className={buttonClassName({ variant: "ghost", size: "sm" })}
            href={uploadUrl(sessionId, name)}
            download={name}
          >
            <Icon name="download" size={14} /> Скачать
          </a>
          <button
            type="button"
            className="ui-icon-btn ui-icon-btn-sm"
            aria-label="Закрыть предпросмотр"
            onClick={onClose}
          >
            <Icon name="close" size={14} />
          </button>
        </div>
        <div className="viewer-scroll">
          <FileViewerContent state={state} sessionId={sessionId} name={name} />
        </div>
      </div>
    </div>
  );
}
