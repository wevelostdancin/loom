import { memo } from "react";

import type { UserTurnItem } from "../../lib/transcript/group";

/** The user's task: right-aligned neutral bubble, the only "message" in the log. */
export const Turn = memo(function Turn({ item }: { item: UserTurnItem }) {
  return (
    <div className="tx-turn">
      <div className="tx-turn-bubble">{item.text}</div>
      {item.clock ? <time className="tx-turn-meta">{item.clock}</time> : null}
    </div>
  );
});
