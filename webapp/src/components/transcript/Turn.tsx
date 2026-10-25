import { memo } from "react";

import type { UserTurnItem } from "../../lib/transcript/group";

/**
 * The operator's request, rendered as the opening entry of the run ledger: a
 * left-ruled brief, not a chat bubble. The same block anatomy is used by the
 * gate (amber rule) and the result (green rule), so the transcript reads as a
 * pipeline run rather than a conversation.
 */
export const Turn = memo(function Turn({ item }: { item: UserTurnItem }) {
  return (
    <div className="tx-brief">
      <div className="tx-brief-head">
        <span className="tx-brief-label">Задача</span>
        {item.clock ? (
          <time className="tx-brief-clock" dateTime={item.clock}>
            {item.clock}
          </time>
        ) : null}
      </div>
      <p className="tx-brief-text">{item.text}</p>
    </div>
  );
});
