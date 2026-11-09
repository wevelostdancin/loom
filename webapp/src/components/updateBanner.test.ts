import { createElement, type ReactElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { UpdateState } from "../store/appStore";
import { UpdateBanner, updateHeadline } from "./UpdateBanner";
import { UpdateDialog } from "./UpdateDialog";

/** The banner is hidden unless the server reported an update. */
const NO_UPDATE: UpdateState = {
  available: false,
  behindCount: 0,
  remoteDate: null,
  uiSupported: true,
  running: false,
  restarting: false,
  steps: [],
  error: null,
};

const state = (patch: Partial<UpdateState>): UpdateState => ({ ...NO_UPDATE, ...patch });

const render = (element: ReactElement): string => renderToStaticMarkup(element);

describe("updateHeadline", () => {
  it("says how far behind the deployment is, with the remote date", () => {
    expect(updateHeadline({ behindCount: 3, remoteDate: "2026-11-08" })).toBe(
      "Доступно обновление: 3 коммита от 08.11.2026",
    );
  });

  it("declines the commit count in Russian", () => {
    const count = (n: number) => updateHeadline({ behindCount: n, remoteDate: null });
    expect(count(1)).toBe("Доступно обновление: 1 коммит");
    expect(count(2)).toBe("Доступно обновление: 2 коммита");
    expect(count(5)).toBe("Доступно обновление: 5 коммитов");
    expect(count(21)).toBe("Доступно обновление: 21 коммит");
  });

  it("keeps the date readable when the server sends none", () => {
    expect(updateHeadline({ behindCount: 2, remoteDate: null })).toBe(
      "Доступно обновление: 2 коммита",
    );
    expect(updateHeadline({ behindCount: 0, remoteDate: "2026-11-08" })).toBe(
      "Доступно обновление от 08.11.2026",
    );
    expect(updateHeadline({ behindCount: 0, remoteDate: null })).toBe("Доступно обновление");
  });
});

describe("UpdateBanner", () => {
  it("renders nothing while the server reports no update", () => {
    expect(render(createElement(UpdateBanner, { update: NO_UPDATE, onUpdate: () => {} }))).toBe("");
  });

  it("offers the one-button update when the deployment can update itself", () => {
    const html = render(
      createElement(UpdateBanner, {
        update: state({ available: true, behindCount: 3, remoteDate: "2026-11-08" }),
        onUpdate: () => {},
      }),
    );
    expect(html).toContain("Доступно обновление: 3 коммита от 08.11.2026");
    expect(html).toContain("Обновить и перезапустить");
  });

  it("gives docker deployments the host command instead of a button", () => {
    const html = render(
      createElement(UpdateBanner, {
        update: state({ available: true, behindCount: 2, uiSupported: false }),
        onUpdate: () => {},
      }),
    );
    expect(html).toContain("Обновите на хосте:");
    expect(html).toContain("docker compose build --pull");
    expect(html).toContain("up -d");
    expect(html).not.toContain("Обновить и перезапустить");
  });
});

describe("UpdateDialog", () => {
  it("shows the log of every step and the failure the server returned", () => {
    const html = render(
      createElement(UpdateDialog, {
        update: state({
          available: true,
          steps: [
            { name: "preflight", ok: true, log: "рабочее дерево чистое" },
            { name: "pull", ok: false, log: "fatal: расхождение веток" },
          ],
          error: "Расхождение веток: обновите вручную по инструкции в docs/updates.md.",
        }),
        onClose: () => {},
      }),
    );
    expect(html).toContain("preflight");
    expect(html).toContain("рабочее дерево чистое");
    expect(html).toContain("fatal: расхождение веток");
    expect(html).toContain('data-ok="false"');
    expect(html).toContain("Расхождение веток: обновите вручную");
    expect(html).toContain('role="alert"');
  });

  it("says the server is restarting once the update succeeded", () => {
    const html = render(
      createElement(UpdateDialog, {
        update: state({
          available: true,
          restarting: true,
          steps: [{ name: "pull", ok: true, log: "fast-forward" }],
        }),
        onClose: () => {},
      }),
    );
    expect(html).toContain("Сервер перезапускается");
    expect(html).not.toContain('role="alert"');
  });

  it("shows progress before the first step arrives", () => {
    const html = render(
      createElement(UpdateDialog, {
        update: state({ available: true, running: true }),
        onClose: () => {},
      }),
    );
    expect(html).toContain("Обновляю");
  });
});
