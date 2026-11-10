import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { PreviewResponse } from "../api/types";
import { FileViewer, FileViewerContent, projectStructure } from "./FileViewer";

const BASE = { name: "counts.tsv", size: 2048, truncated: false } as const;

function render(preview: PreviewResponse): string {
  return renderToStaticMarkup(
    createElement(FileViewerContent, {
      state: { status: "ready", preview },
      sessionId: "S1",
      name: preview.name,
    }),
  );
}

function renderState(state: Parameters<typeof FileViewerContent>[0]["state"]): string {
  return renderToStaticMarkup(
    createElement(FileViewerContent, { state, sessionId: "S1", name: "a.tsv" }),
  );
}

describe("FileViewerContent: table", () => {
  it("renders a monospace table under a sticky header", () => {
    const html = render({
      ...BASE,
      kind: "table",
      table: {
        columns: ["sample", "count"],
        rows: [
          ["S1", "120"],
          ["S2", "98"],
        ],
      },
    });

    expect(html).toContain("<table");
    expect(html).toContain('class="viewer-table mono"');
    expect(html).toContain('scope="col"');
    expect(html).toContain("viewer-table-wrap");
    expect(html).toContain("sample");
    expect(html).toContain("S2");
    expect(html).toContain("98");
  });

  it("says so when the server sent no table payload", () => {
    const html = render({ ...BASE, kind: "table" });
    expect(html).toContain("Сервер не вернул данные таблицы");
  });
});

describe("FileViewerContent: vcf", () => {
  it("renders the meta lines and the variant table", () => {
    const html = render({
      ...BASE,
      name: "variants.vcf",
      kind: "vcf",
      vcf: {
        meta: ["##fileformat=VCFv4.2", "##source=loom"],
        columns: ["CHROM", "POS", "REF"],
        rows: [["chr1", "100", "A"]],
      },
    });

    expect(html).toContain("##fileformat=VCFv4.2");
    expect(html).toContain("viewer-vcf-meta");
    expect(html).toContain("CHROM");
    expect(html).toContain("chr1");
  });
});

describe("FileViewerContent: structure", () => {
  it("draws the projected structure and its summary", () => {
    const html = render({
      ...BASE,
      name: "protein.pdb",
      kind: "structure",
      structure: {
        format: "pdb",
        atoms: 4,
        residues: 2,
        chains: ["A", "B"],
        points: [
          [0, 0, 0],
          [1, 0, 0],
          [1, 1, 0],
          [0, 1, 1],
        ],
      },
    });

    expect(html).toContain("<svg");
    expect(html).toContain('role="img"');
    expect(html).toContain("PDB");
    expect(html).toContain("атом");
    expect(html).toContain("остатк");
    expect(html).toContain("цепи: A, B");
    expect(html).toContain("<path");
    expect(html).toContain("<circle");
  });

  it("projects the same points to the same drawing", () => {
    const points = [
      [0, 0, 0],
      [5, 2, 1],
      [-3, 4, 2],
      [2, -6, 1],
    ];

    const first = projectStructure(points);
    const second = projectStructure(points);

    expect(first).toEqual(second);
    expect(first?.path.startsWith("M")).toBe(true);
    expect(first?.path).toContain(" L");
    expect(first?.dots).toHaveLength(points.length);
    for (const dot of first?.dots ?? []) {
      expect(dot.x).toBeGreaterThanOrEqual(0);
      expect(dot.x).toBeLessThanOrEqual(100);
      expect(dot.y).toBeGreaterThanOrEqual(0);
      expect(dot.y).toBeLessThanOrEqual(100);
    }
  });

  it("keeps a 20000-point structure to one decimated path", () => {
    const points = Array.from({ length: 20000 }, (_, index) => [
      index % 100,
      index % 37,
      index % 11,
    ]);

    const geometry = projectStructure(points);

    expect(geometry?.dots).toEqual([]);
    const tokens = geometry?.path.split(" ") ?? [];
    expect(tokens.length).toBeLessThan(5000);
    expect(tokens[0]?.startsWith("M")).toBe(true);
  });

  it("has no drawing for a file without coordinates", () => {
    expect(projectStructure([])).toBeNull();
  });
});

describe("FileViewerContent: fasta and text", () => {
  it("renders each FASTA record with its length and sequence head", () => {
    const html = render({
      ...BASE,
      name: "seq.fasta",
      kind: "fasta",
      fasta: {
        records: [
          { id: "seq1", description: "demo record", length: 12, sequence_head: "ACGTACGTACGT" },
        ],
      },
    });

    expect(html).toContain("&gt;seq1");
    expect(html).toContain("demo record");
    expect(html).toContain("ACGTACGTACGT");
    expect(html).toContain("12");
  });

  it("renders text in a preformatted block", () => {
    const html = render({
      ...BASE,
      name: "notes.txt",
      kind: "text",
      text: { content: "первая строка\nвторая строка" },
    });

    expect(html).toContain("<pre");
    expect(html).toContain("первая строка");
  });

  it("marks a partial preview and keeps the server note", () => {
    const html = render({
      ...BASE,
      kind: "text",
      truncated: true,
      note: "показаны первые 16 КБ",
      text: { content: "x" },
    });

    expect(html).toContain("показано частично");
    expect(html).toContain("показаны первые 16 КБ");
  });
});

describe("FileViewerContent: binary", () => {
  it("explains the file and links the download", () => {
    const html = render({
      ...BASE,
      name: "reads.bam",
      kind: "binary",
      note: "gzip-сжатый файл",
    });

    expect(html).toContain("gzip-сжатый файл");
    expect(html).toContain('href="/uploads/S1/reads.bam"');
    expect(html).toContain("download=");
  });
});

describe("FileViewerContent: loading and error", () => {
  it("announces the read in progress", () => {
    const html = renderState({ status: "loading" });

    expect(html).toContain('role="status"');
    expect(html).toContain("Читаю файл");
  });

  it("shows the failure with the download still one click away", () => {
    const html = renderState({ status: "error", error: "HTTP 404" });

    expect(html).toContain('role="alert"');
    expect(html).toContain("HTTP 404");
    expect(html).toContain('href="/uploads/S1/a.tsv"');
  });
});

describe("FileViewer", () => {
  it("is a labelled modal dialog that opens on the file's name", () => {
    const html = renderToStaticMarkup(
      createElement(FileViewer, { sessionId: "S1", name: "counts.tsv", onClose: () => {} }),
    );

    expect(html).toContain('role="dialog"');
    expect(html).toContain('aria-modal="true"');
    expect(html).toContain("counts.tsv");
    expect(html).toContain('aria-label="Закрыть предпросмотр"');
    // The first render is the loading state: the fetch starts in an effect.
    expect(html).toContain("Читаю файл");
  });
});
