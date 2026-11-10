import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { NotebookViewer, parseNotebook } from "./NotebookViewer";

const NOTEBOOK = JSON.stringify({
  cells: [
    { cell_type: "markdown", source: ["# Солевой стресс\n", "Корпус и гипотезы."] },
    {
      cell_type: "code",
      execution_count: 3,
      source: "print('hi')",
      outputs: [
        { output_type: "stream", text: ["hi\n"] },
        { output_type: "execute_result", data: { "text/plain": "42" } },
        {
          output_type: "error",
          ename: "ValueError",
          evalue: "bad",
          traceback: ["ValueError: bad"],
        },
        {
          output_type: "display_data",
          data: { "image/png": "iVBORw0KGgo=" },
        },
      ],
    },
    { cell_type: "code", execution_count: null, source: "x = 1", outputs: [] },
  ],
});

describe("notebook viewer", () => {
  it("parses nbformat JSON and refuses anything else", () => {
    expect(parseNotebook(NOTEBOOK)?.cells).toHaveLength(3);
    expect(parseNotebook("{not json")).toBeNull();
    expect(parseNotebook(JSON.stringify({ cells: "no" }))).toBeNull();
  });

  it("renders markdown cells, code cells with their input prompt, and outputs", () => {
    const html = renderToStaticMarkup(createElement(NotebookViewer, { source: NOTEBOOK }));

    expect(html).toContain("Солевой стресс");
    expect(html).toContain("Корпус и гипотезы.");
    expect(html).toContain("[In 3]");
    expect(html).toContain("[In  ]");
    expect(html).toContain("print(");
    expect(html).toContain("hi");
    expect(html).toContain("42");
    expect(html).toContain("ValueError: bad");
    expect(html).toContain("data:image/png;base64,iVBORw0KGgo=");
  });

  it("shows the clean-run badge the platform writes into the notebook", () => {
    const clean = JSON.stringify({
      cells: [{ cell_type: "code", execution_count: 1, source: "x = 1", outputs: [] }],
      metadata: { loom: { schema: 1, clean_run: true, cells: 1 } },
    });
    const dirty = JSON.stringify({
      cells: [{ cell_type: "code", execution_count: 1, source: "x = 1", outputs: [] }],
      metadata: { loom: { schema: 1, clean_run: false, cells: 1 } },
    });

    expect(parseNotebook(clean)?.run?.clean_run).toBe(true);
    expect(parseNotebook(dirty)?.run?.clean_run).toBe(false);
    expect(parseNotebook(NOTEBOOK)?.run).toBeUndefined();
    expect(renderToStaticMarkup(createElement(NotebookViewer, { source: clean }))).toContain(
      "✓ Clean Run",
    );
    expect(renderToStaticMarkup(createElement(NotebookViewer, { source: dirty }))).toContain(
      "Прогон без Restart",
    );
    expect(renderToStaticMarkup(createElement(NotebookViewer, { source: NOTEBOOK }))).toContain(
      "Чистый прогон не зафиксирован",
    );
  });

  it("says the file is not a notebook instead of rendering an empty page", () => {
    const html = renderToStaticMarkup(createElement(NotebookViewer, { source: "nope" }));
    expect(html).toContain("не .ipynb");
  });
});
