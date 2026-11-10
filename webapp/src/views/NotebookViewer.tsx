/**
 * Notebook viewer (spec §5): an .ipynb is evidence, not an opaque download.
 *
 * The file is parsed in the browser — nbformat is plain JSON — and rendered the
 * way a reader opens it: markdown cells as prose, code cells with their input
 * prompt, and every output (streams, results, errors, inline PNG figures).
 */

import { useMemo } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

interface NotebookOutput {
  output_type?: string;
  text?: unknown;
  data?: Record<string, unknown>;
  ename?: string;
  evalue?: string;
  traceback?: unknown;
}

interface NotebookCell {
  cell_type?: string;
  source?: unknown;
  execution_count?: number | null;
  outputs?: NotebookOutput[];
}

/** The run record the platform writes into the notebook (NotebookTools). */
export interface NotebookRun {
  clean_run?: boolean;
  cells?: number;
  schema?: number;
}

export interface NotebookDocument {
  cells: NotebookCell[];
  run?: NotebookRun;
}

/** Parse the JSON of an .ipynb; anything else is "not a notebook", not a crash. */
export function parseNotebook(source: string): NotebookDocument | null {
  try {
    const parsed = JSON.parse(source) as { cells?: unknown; metadata?: unknown };
    if (!parsed || typeof parsed !== "object" || !Array.isArray(parsed.cells)) return null;
    const metadata = parsed.metadata;
    const loom =
      metadata && typeof metadata === "object" ? (metadata as { loom?: unknown }).loom : undefined;
    const run =
      loom && typeof loom === "object" && typeof (loom as NotebookRun).clean_run === "boolean"
        ? (loom as NotebookRun)
        : undefined;
    return { cells: parsed.cells as NotebookCell[], run };
  } catch {
    return null;
  }
}

/** A cell source or an output text is a string or a list of lines. */
function textOf(value: unknown): string {
  if (typeof value === "string") return value;
  if (Array.isArray(value)) return value.map((item) => String(item)).join("");
  return "";
}

function OutputView({ output }: { output: NotebookOutput }) {
  const type = output.output_type;
  if (type === "stream") {
    const text = textOf(output.text);
    return text ? <pre className="nb-output mono">{text}</pre> : null;
  }
  if (type === "execute_result") {
    const text = textOf(output.data?.["text/plain"]);
    return text ? <pre className="nb-output mono">{text}</pre> : null;
  }
  if (type === "error") {
    const trace =
      textOf(output.traceback) || [output.ename, output.evalue].filter(Boolean).join(": ");
    return trace ? <pre className="nb-error mono">{trace}</pre> : null;
  }
  if (type === "display_data" || type === "update_display_data") {
    const image = output.data?.["image/png"];
    if (typeof image === "string" && image.length > 0) {
      return (
        <img
          className="nb-figure"
          src={`data:image/png;base64,${image}`}
          alt="График из ноутбука"
        />
      );
    }
    const text = textOf(output.data?.["text/plain"]);
    return text ? <pre className="nb-output mono">{text}</pre> : null;
  }
  return null;
}

function CellView({ cell, index }: { cell: NotebookCell; index: number }) {
  const source = textOf(cell.source);
  if (cell.cell_type === "markdown") {
    return (
      <section className="nb-cell nb-cell-markdown" aria-label={`Ячейка ${index + 1}`}>
        <div className="md nb-markdown">
          <ReactMarkdown remarkPlugins={[remarkGfm]}>{source}</ReactMarkdown>
        </div>
      </section>
    );
  }
  if (cell.cell_type !== "code") return null;
  const outputs = cell.outputs ?? [];
  return (
    <section className="nb-cell nb-cell-code" aria-label={`Ячейка ${index + 1}`}>
      <div className="nb-cell-head">
        <span className="nb-in mono">[In {cell.execution_count ?? " "}]</span>
      </div>
      <pre className="nb-code mono">{source}</pre>
      {outputs.length > 0 ? (
        <div className="nb-outputs">
          {outputs.map((output, outputIndex) => (
            <OutputView key={outputIndex} output={output} />
          ))}
        </div>
      ) : null}
    </section>
  );
}

export function NotebookViewer({ source }: { source: string }) {
  const notebook = useMemo(() => parseNotebook(source), [source]);
  if (!notebook) {
    return <p className="artifact-preview-error">Не удалось прочитать ноутбук: это не .ipynb.</p>;
  }
  return (
    <article className="nb" aria-label="Ноутбук">
      <p className="nb-run" data-clean={notebook.run?.clean_run === true ? "true" : "false"}>
        {notebook.run?.clean_run === true
          ? "✓ Clean Run (Restart & Run All)"
          : notebook.run
            ? "Прогон без Restart & Run All: числа могли прийти из состояния прошлых ячеек"
            : "Чистый прогон не зафиксирован в ноутбуке"}
      </p>
      {notebook.cells.map((cell, index) => (
        <CellView key={index} cell={cell} index={index} />
      ))}
    </article>
  );
}
