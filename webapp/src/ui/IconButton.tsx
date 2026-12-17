import type { ButtonHTMLAttributes } from "react";

import type { ButtonSize } from "./Button";

import "./ui.css";

export interface IconButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  /** Accessible name — also used as the native tooltip. */
  label: string;
  size?: ButtonSize;
  /** Rotates the icon; used for refresh actions while a request is in flight. */
  spinning?: boolean;
}

export function IconButton({
  label,
  size = "md",
  spinning = false,
  className,
  type = "button",
  children,
  ...rest
}: IconButtonProps) {
  return (
    <button
      {...rest}
      type={type}
      aria-busy={rest["aria-busy"] ?? (spinning ? true : undefined)}
      aria-label={label}
      title={rest.title ?? label}
      className={["ui-icon-btn", `ui-icon-btn-${size}`, className].filter(Boolean).join(" ")}
    >
      <span className={spinning ? "ui-icon-spin" : undefined}>{children}</span>
    </button>
  );
}
