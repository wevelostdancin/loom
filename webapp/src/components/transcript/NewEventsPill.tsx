import { memo } from "react";

import { plural } from "../../lib/format";
import { Icon } from "../Icons";

/** "↓ N новых событий · К последним" — shown only while the log is unpinned. */
export const NewEventsPill = memo(function NewEventsPill({
  count,
  onClick,
}: {
  count: number;
  onClick: () => void;
}) {
  if (count <= 0) return null;
  const label = `${count} ${plural(count, "новое событие", "новых события", "новых событий")}`;
  return (
    <button
      type="button"
      className="tx-pill"
      onClick={onClick}
      aria-label={`${label}. К последним`}
    >
      <Icon name="chevron" size={12} className="tx-pill-chevron" />
      <span className="tx-pill-count">{label}</span>
      <span className="tx-pill-action">К последним</span>
    </button>
  );
});
