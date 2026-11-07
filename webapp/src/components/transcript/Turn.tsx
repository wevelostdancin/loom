import { memo } from "react";

import type { UserTurnItem } from "../../lib/transcript/group";

/** The operator's message: a chat bubble, not a run-ledger header. */
export const Turn = memo(function Turn({ item }: { item: UserTurnItem }) {
  return (
    <div className="tx-brief">
      <p className="tx-brief-text">{item.text}</p>
      {item.clock ? (
        <time className="tx-brief-clock" dateTime={item.clock}>
          {item.clock}
        </time>
      ) : null}
    </div>
  );
});

/** The in-flight answer (UI brief §5): an ephemeral «говорит…» block with the
 * growing text — no card, no frame, the final message's colours. It lives only
 * while the stream does; the settled message replaces it. */
export const Speaking = memo(function Speaking({ text }: { text: string }) {
  return (
    <div className="tx-speaking">
      <p className="tx-speaking-label" role="status">
        говорит…
      </p>
      <div className="tx-assistant-body tx-speaking-text">{text}</div>
    </div>
  );
});
