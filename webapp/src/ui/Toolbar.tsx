import type { ReactNode } from "react";

import "./ui.css";

export interface ToolbarProps {
  children: ReactNode;
  /** Right-aligned controls (refresh, totals). */
  end?: ReactNode;
  className?: string;
}

export function Toolbar({ children, end, className }: ToolbarProps) {
  return (
    <div className={["ui-toolbar", className].filter(Boolean).join(" ")}>
      <div className="ui-toolbar-main">{children}</div>
      {end ? <div className="ui-toolbar-end">{end}</div> : null}
    </div>
  );
}
