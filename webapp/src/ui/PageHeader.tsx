import type { ReactNode } from "react";

import "./ui.css";

export interface PageHeaderProps {
  /** Exactly one h1 per view; the shell never repeats it. */
  title: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
  className?: string;
  id?: string;
}

export function PageHeader({ title, description, actions, className, id }: PageHeaderProps) {
  return (
    <header className={["ui-page-header", className].filter(Boolean).join(" ")}>
      <div className="ui-page-header-text">
        <h1 className="ui-page-title" id={id}>
          {title}
        </h1>
        {description ? <p className="ui-page-description">{description}</p> : null}
      </div>
      {actions ? <div className="ui-page-actions">{actions}</div> : null}
    </header>
  );
}
