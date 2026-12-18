/** Inline icon set — 1.6px strokes on a 16px grid, monochrome like the chrome. */

export type IconName =
  | "logo"
  | "sessions"
  | "batch"
  | "pipelines"
  | "history"
  | "settings"
  | "sun"
  | "moon"
  | "search"
  | "plus"
  | "send"
  | "check"
  | "close"
  | "download"
  | "refresh"
  | "menu"
  | "clock"
  | "cpu"
  | "terminal"
  | "list"
  | "report"
  | "cost"
  | "chevron"
  | "chevronRight"
  | "alert"
  | "stop"
  | "retry"
  | "more"
  | "pin"
  | "external"
  | "copy"
  | "keyboard"
  | "filter"
  | "inbox"
  | "share"
  | "folder"
  | "archive"
  | "subagent";

const PATHS: Record<Exclude<IconName, "logo">, string> = {
  sessions: "M3 4.5h10A2.5 2.5 0 0 1 15.5 7v3.5A2.5 2.5 0 0 1 13 13H7l-4 2.5V4.5Z",
  batch: "M2.5 5.5 8 2.5l5.5 3L8 8.5l-5.5-3Zm0 4.8L8 13.3l5.5-3M2.5 7.3v4.2M13.5 7.3v4.2",
  pipelines: "M3 4h4v3.5H3V4Zm6 5h4v3.5H9V9ZM3 12.5h4V16H3v-3.5Zm4-6.8h2V9H7M9 10.8h-2V14",
  history: "M8 4.5A3.5 3.5 0 1 1 4.5 8M8 1.8V4.5M8 4.5H5.6M8 6.6V8l1.6 1",
  settings:
    "M8 5.8a2.2 2.2 0 1 0 0 4.4 2.2 2.2 0 0 0 0-4.4Zm5.6 2.2c0 .3 0 .6-.1.9l1.3 1-1.1 1.9-1.6-.5c-.5.4-1 .7-1.6.8l-.3 1.6H8l-.3-1.6c-.6-.2-1.1-.4-1.6-.8l-1.6.5-1.1-1.9 1.3-1a6.4 6.4 0 0 1 0-1.8l-1.3-1 1.1-1.9 1.6.5c.5-.4 1-.7 1.6-.8L8 2.2h2.2l.3 1.6c.6.2 1.1.4 1.6.8l1.6-.5 1.1 1.9-1.3 1c.1.3.1.6.1.9Z",
  sun: "M8 5.4a2.6 2.6 0 1 0 0 5.2 2.6 2.6 0 0 0 0-5.2ZM8 1.6v1.4M8 13v1.4M1.6 8h1.4M13 8h1.4M3.5 3.5l1 1M11.5 11.5l1 1M12.5 3.5l-1 1M4.5 11.5l-1 1",
  moon: "M13.4 9.6A5.6 5.6 0 0 1 6.4 2.6a5.6 5.6 0 1 0 7 7Z",
  search: "M7.2 2.8a4.4 4.4 0 1 0 0 8.8 4.4 4.4 0 0 0 0-8.8Zm3.2 7.6 3 3",
  plus: "M8 3.4v9.2M3.4 8h9.2",
  send: "M8 13V3.4M4.2 7.2 8 3.4l3.8 3.8",
  check: "M3.2 8.4l3 3 6.6-6.8",
  close: "M4 4l8 8M12 4l-8 8",
  download: "M8 3v7.2M5 7.4 8 10.4l3-3M3.2 12.8h9.6",
  refresh: "M12.8 8A4.8 4.8 0 1 1 8 3.2M12.8 3v2.6H10.2",
  menu: "M2.5 4.5h11M2.5 8h11M2.5 11.5h11",
  clock: "M8 2.8a5.2 5.2 0 1 0 0 10.4A5.2 5.2 0 0 0 8 2.8ZM8 5v3.2l2 1.4",
  cpu: "M5 3h6a2 2 0 0 1 2 2v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2Zm1.6 3h2.8v4H6.6V6ZM5 1v2M11 1v2M5 13v2M11 13v2M1 5h2M1 11h2M13 5h2M13 11h2",
  terminal: "M2.6 3.4h10.8v9.2H2.6V3.4Zm2.2 2.8 2 1.8-2 1.8M8.4 10.2h3",
  list: "M9 6h11M9 12h11M9 18h11M4 6h.01M4 12h.01M4 18h.01",
  report: "M4 2.4h5.4L12.6 5.6v8H4v-11.2Zm5.2 0v3.4h3.4M5.8 8h5M5.8 10.4h5",
  cost: "M8 2.6a5.4 5.4 0 1 0 0 10.8A5.4 5.4 0 0 0 8 2.6Zm1.8 4.2c0-.9-.8-1.5-1.8-1.5s-1.7.6-1.7 1.4c0 .9.6 1.2 1.7 1.5 1.2.3 1.9.6 1.9 1.6 0 .9-.8 1.5-1.9 1.5s-1.9-.6-1.9-1.5M8 3.8v1.1M8 10.2v1.1",
  chevron: "M5.4 6.4 8 9l2.6-2.6",
  chevronRight: "M6.4 4.6 9.8 8l-3.4 3.4",
  alert: "M8 2.4 14 13H2L8 2.4ZM8 6.2v3.4M8 11.2v.4",
  stop: "M4.4 4.4h7.2v7.2H4.4z",
  retry: "M3.2 8a4.8 4.8 0 1 0 1.5-3.5M3.2 2.8v2.8h2.8",
  more: "M4 8h.01M8 8h.01M12 8h.01",
  pin: "M9.6 2.4 13.6 6.4M8.2 3.8l4 4M6.4 9.6l-3.2 3.2M5 4.6l6.4 6.4-2.2 2.2-3.4-.6-2-2-.6-3.4L5 4.6Z",
  external:
    "M9.4 2.6H13.4V6.6M13.4 2.6 8 8M11.4 10.4v2.4a1 1 0 0 1-1 1H3.6a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h2.6",
  copy: "M5.6 5.6h7v7h-7v-7ZM3.4 10.6v-7h7",
  keyboard: "M2 5h12v6H2V5Zm2 1.5h.01M6.5 6.5h.01M9 6.5h.01M11.5 6.5h.01M4 9h8",
  filter: "M2.6 3.4h10.8l-4.2 5v3.8L6.8 11V8.4L2.6 3.4Z",
  inbox: "M2.4 9.2 4.4 3.2h7.2l2 6v3.4H2.4V9.2Zm0 0h3.2l.8 1.4h3.2l.8-1.4h3.2",
  share:
    "M6 8.2 10 6M6 9.8l4 2.2M12 4.2a1.8 1.8 0 1 0 0 3.6 1.8 1.8 0 0 0 0-3.6ZM4 7.4a1.8 1.8 0 1 0 0 3.6 1.8 1.8 0 0 0 0-3.6Zm8 5.6a1.8 1.8 0 1 0 0 3.6 1.8 1.8 0 0 0 0-3.6Z",
  folder: "M2.4 4.2h4l1.2 1.4h5.8v7.2H2.4V4.2Z",
  archive: "M2.4 3.4h11.2v3H2.4v-3Zm1 3h9.2v7.2H3.4V6.4Zm3 2h3.2",
  // A delegated child: one call branching into a bounded run of its own.
  subagent:
    "M3 8h2.4M5.4 4.4v7.2M5.4 4.4h2.2M5.4 11.6h2.2M12 3.4a1.6 1.6 0 1 0 0 3.2 1.6 1.6 0 0 0 0-3.2ZM12 9.4a1.6 1.6 0 1 0 0 3.2 1.6 1.6 0 0 0 0-3.2Z",
};

export function Icon({
  name,
  size = 16,
  className,
}: {
  name: IconName;
  size?: number;
  className?: string;
}) {
  if (name === "logo") {
    return (
      <svg width={size} height={size} viewBox="0 0 32 32" aria-hidden="true" className={className}>
        <rect width="32" height="32" rx="9" fill="var(--loom-bg-l3)" />
        <path
          d="M10 8.5v15M10 16h6.4c2.9 0 4.4 1.5 4.4 4.3V23.5M22.4 8.5v6.6"
          stroke="var(--loom-accent)"
          strokeWidth="2.2"
          strokeLinecap="round"
        />
        <circle cx="22.4" cy="8.5" r="1.9" fill="var(--loom-label-1)" />
      </svg>
    );
  }
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.6}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      className={className}
    >
      <path d={PATHS[name]} />
    </svg>
  );
}
