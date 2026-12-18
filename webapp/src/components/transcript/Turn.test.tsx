import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { Speaking } from "./Turn";

describe("Speaking", () => {
  it("renders the settled prefix as markdown and the tail as plain text", () => {
    const html = renderToStaticMarkup(createElement(Speaking, { text: "**итог**\n\nхвост" }));

    expect(html).toContain("<strong>итог</strong>");
    expect(html).toContain("хвост");
  });
});
