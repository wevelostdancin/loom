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
