import { memo, useCallback, useEffect, useRef, useState } from "react";

/** Serialise an event payload for the mono block. */
export function payloadText(value: unknown): string {
  if (typeof value === "string") return value;
  if (value == null) return "";
  try {
    return JSON.stringify(value, null, 2) ?? String(value);
  } catch {
    return String(value);
  }
}

async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fall through to the legacy path (insecure context, denied permission).
  }
  try {
    const area = document.createElement("textarea");
    area.value = text;
    area.readOnly = true;
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.append(area);
    area.select();
    const ok = document.execCommand("copy");
    area.remove();
    return ok;
  } catch {
    return false;
  }
}

function CopyIcon() {
  return (
    <svg
      width={14}
      height={14}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.6}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M5.5 5.5V3.2h7.3v7.3h-2.3M3.2 5.5h7.3v7.3H3.2V5.5Z" />
    </svg>
  );
}

/** Copy-to-clipboard icon button with visible "Скопировано" feedback. */
export const CopyButton = memo(function CopyButton({
  text,
  label = "Скопировать",
  className,
}: {
  text: string;
  label?: string;
  className?: string;
}) {
  const [state, setState] = useState<"idle" | "done" | "failed">("idle");
  const timer = useRef<number | null>(null);

  useEffect(
    () => () => {
      if (timer.current != null) window.clearTimeout(timer.current);
    },
    [],
  );

  const onClick = useCallback(async () => {
    const ok = await copyText(text);
    setState(ok ? "done" : "failed");
    if (timer.current != null) window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => setState("idle"), 1600);
  }, [text]);

  const title =
    state === "done" ? "Скопировано" : state === "failed" ? "Не удалось скопировать" : label;

  return (
    <button
      type="button"
      className={`tx-icon-btn${className ? ` ${className}` : ""}`}
      data-state={state}
      onClick={() => void onClick()}
      title={title}
      aria-label={title}
    >
      <CopyIcon />
      <span className="tx-sr-only" role="status">
        {state === "idle" ? "" : title}
      </span>
    </button>
  );
});

/** Mono payload block: 12/19, scrolls vertically, wraps long unbroken strings. */
export const PayloadBlock = memo(function PayloadBlock({
  value,
  id,
  label = "payload",
}: {
  value: unknown;
  id?: string;
  label?: string;
}) {
  const text = payloadText(value);
  return (
    <div className="tx-payload" id={id}>
      <div className="tx-payload-head">
        <span className="tx-payload-label">{label}</span>
        <CopyButton text={text} label="Скопировать payload" />
      </div>
      <pre className="tx-payload-code">{text}</pre>
    </div>
  );
});
