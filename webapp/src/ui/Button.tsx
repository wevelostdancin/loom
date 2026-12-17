import { forwardRef, type ButtonHTMLAttributes } from "react";

import "./ui.css";

export type ButtonVariant = "primary" | "secondary" | "ghost" | "danger";
export type ButtonSize = "sm" | "md";

export interface ButtonClassNameOptions {
  variant?: ButtonVariant;
  size?: ButtonSize;
  className?: string;
}

/** Shared class recipe, so anchors that must look like buttons stay in sync. */
export function buttonClassName({
  variant = "secondary",
  size = "md",
  className,
}: ButtonClassNameOptions = {}): string {
  return ["ui-btn", `ui-btn-${variant}`, `ui-btn-${size}`, className].filter(Boolean).join(" ");
}

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  size?: ButtonSize;
  /** Shows a spinner, marks the button busy and blocks a second press. */
  loading?: boolean;
}

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  {
    variant = "secondary",
    size = "md",
    loading = false,
    className,
    type = "button",
    disabled,
    children,
    ...rest
  },
  ref,
) {
  return (
    <button
      {...rest}
      ref={ref}
      type={type}
      disabled={disabled || loading}
      aria-busy={rest["aria-busy"] ?? (loading ? true : undefined)}
      data-loading={loading ? "true" : undefined}
      className={buttonClassName({ variant, size, className })}
    >
      {children}
    </button>
  );
});
