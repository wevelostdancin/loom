import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { UpdateSettings } from "./UpdateSettings";

// The app's unit environment is Node (no DOM), so the section is rendered to
// static markup: this proves the labels and the pre-check state a user sees
// before any request. The check/apply decisions live in ../lib/update.ts and
// are covered there; the visual suite renders the dialog with axe.
function render(): string {
  return renderToStaticMarkup(createElement(UpdateSettings, {}));
}

describe("UpdateSettings", () => {
  it("shows the running build and the explicit check action", () => {
    const html = render();

    expect(html).toContain("Обновление");
    expect(html).toContain("Проверить обновления");
    expect(html).toContain("Версия");
    expect(html).toContain("Коммит");
    expect(html).toContain("Развёртывание");
  });

  it("offers no update button before an explicit check", () => {
    const html = render();

    // The only button is the check: a boot-time probe must not surface an
    // update affordance on its own (the plan removed the boot check).
    expect(html.match(/<button/g)).toHaveLength(1);
    expect(html).not.toContain("Обновить");
  });

  it("does not open a confirmation dialog until the user asks", () => {
    expect(render()).not.toContain("Обновить Loom?");
  });
});
