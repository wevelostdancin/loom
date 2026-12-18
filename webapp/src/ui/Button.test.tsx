import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { Button, buttonClassName } from "./Button";
import { IconButton } from "./IconButton";

describe("Button recipe", () => {
  it("keeps one class recipe for buttons and button-shaped anchors", () => {
    expect(buttonClassName()).toBe("ui-btn ui-btn-secondary ui-btn-md");
    expect(buttonClassName({ variant: "primary", size: "sm", className: "stop-btn" })).toBe(
      "ui-btn ui-btn-primary ui-btn-sm stop-btn",
    );
  });

  it("renders a real button and preserves native props", () => {
    const html = renderToStaticMarkup(
      createElement(Button, { type: "submit", disabled: true, title: "Сохранить" }, "Сохранить"),
    );

    expect(html).toContain('type="submit"');
    expect(html).toContain("disabled");
    expect(html).toContain('title="Сохранить"');
    expect(html).toContain("ui-btn ui-btn-secondary ui-btn-md");
  });

  it("marks a loading button busy and disabled without dropping its label", () => {
    const html = renderToStaticMarkup(
      createElement(Button, { loading: true, "aria-label": "Обновить" }, "Обновляю…"),
    );

    expect(html).toContain('aria-busy="true"');
    expect(html).toContain("disabled");
    expect(html).toContain('data-loading="true"');
    expect(html).toContain("Обновляю…");
    expect(html).toContain('aria-label="Обновить"');
  });

  it("does not override an explicit aria-busy", () => {
    const html = renderToStaticMarkup(
      createElement(Button, { loading: true, "aria-busy": false }, "Сохраняю…"),
    );

    expect(html).toContain('aria-busy="false"');
  });
});

describe("IconButton recipe", () => {
  it("keeps the accessible name, title and recipe classes", () => {
    const html = renderToStaticMarkup(
      createElement(IconButton, { label: "Закрыть", size: "sm", className: "ml-auto" }),
    );

    expect(html).toContain('aria-label="Закрыть"');
    expect(html).toContain('title="Закрыть"');
    expect(html).toContain("ui-icon-btn ui-icon-btn-sm ml-auto");
  });

  it("reports spinning as busy but keeps an explicit aria-busy", () => {
    const spinning = renderToStaticMarkup(
      createElement(IconButton, { label: "Обновить", spinning: true }),
    );
    expect(spinning).toContain('aria-busy="true"');
    expect(spinning).toContain("ui-icon-spin");

    const explicit = renderToStaticMarkup(
      createElement(IconButton, { label: "Обновить", spinning: true, "aria-busy": false }),
    );
    expect(explicit).toContain('aria-busy="false"');
  });
});
