import type { ButtonHTMLAttributes } from "react";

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
}

export function Button({
  variant = "secondary",
  size = "md",
  className,
  type = "button",
  ...rest
}: ButtonProps) {
  return <button {...rest} type={type} className={buttonClassName({ variant, size, className })} />;
}
