import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { ChainBar } from "./ChainBar";

const markup = (percent: number | null): string =>
  renderToStaticMarkup(
    createElement(ChainBar, { label: "Запуск пайплайна", meta: "этап 7 из 13", percent }),
  );

describe("ChainBar", () => {
  it("renders a determinate progressbar whose width is the real percent", () => {
    const html = markup(50);
    expect(html).toContain('role="progressbar"');
    expect(html).toContain('aria-valuenow="50"');
    expect(html).toContain('aria-valuemin="0"');
    expect(html).toContain('aria-valuemax="100"');
    expect(html).toContain("tx-chain-bar-determinate");
    expect(html).toContain("width:50%");
    expect(html).not.toContain("aria-hidden");
  });

  it("keeps the indeterminate strip when the journal has no percent", () => {
    const html = markup(null);
    expect(html).not.toContain("progressbar");
    expect(html).toContain("tx-chain-bar");
    expect(html).toContain("aria-hidden");
  });
});
