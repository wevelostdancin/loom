import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import type { InboxItem } from "../api/types";
import { InboxView } from "./InboxView";

function item(overrides: Partial<InboxItem> = {}): InboxItem {
  return {
    session_id: "session-0001",
    status: "waiting_hitl",
    mode: "reproduce",
    task_text: "Проверить QC",
    actor: "tester",
    pending_type: "plan",
    notification_id: null,
    interaction_type: "approval",
    content: null,
    waiting_since: "2026-01-01T00:00:00Z",
    age_hours: 5,
    ...overrides,
  };
}

function render(items: InboxItem[]): string {
  return renderToStaticMarkup(
    createElement(InboxView, {
      items,
      loading: false,
      onOpen: () => {},
      onRefresh: () => {},
      onDismiss: () => {},
      onClearNotices: () => {},
      onExport: () => {},
    }),
  );
}

describe("InboxView notices", () => {
  it("draws every row with a notification_id as a dismissible notice", () => {
    // A kind the UI has never heard of still arrives with the server's id.
    const html = render([
      item({
        pending_type: "budget_alert",
        notification_id: 42,
        age_hours: 0,
        interaction_type: null,
      }),
    ]);

    expect(html).toContain("Скрыть уведомление: Проверить QC");
    expect(html).toContain("Скрыть уведомления");
    // Notices are facts: no "waiting" age and no interaction label.
    expect(html).not.toContain("0 ч");
    expect(html).not.toContain("подтверждение");
  });

  it("keeps a decision without a notification_id as a decision", () => {
    const html = render([item()]);

    expect(html).toContain("подтверждение");
    expect(html).toContain("5 ч");
    expect(html).not.toContain("Скрыть уведомление");
    expect(html).not.toContain("Скрыть уведомления");
  });
});
