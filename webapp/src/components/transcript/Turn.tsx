import { memo, useMemo } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

import type { UserTurnItem } from "../../lib/transcript/group";
import { splitStreaming } from "../../lib/transcript/streaming";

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

/** Memoised by the settled prefix: a delta inside the unfinished tail must not
 * re-parse the whole answer on every token. */
const SettledMarkdown = memo(function SettledMarkdown({ text }: { text: string }) {
  return <ReactMarkdown remarkPlugins={[remarkGfm]}>{text}</ReactMarkdown>;
});

/** The in-flight answer (UI brief §5): an ephemeral «говорит…» block with the
 * growing text — no card, no frame, the final message's colours. It lives only
 * while the stream does; the settled message replaces it.
 *
 * Plain text, not markdown: re-parsing the whole draft on every token is the
 * other half of the streaming lag, and half-parsed markdown flickers anyway.
 * The settled message is rendered as markdown. */
export const Speaking = memo(function Speaking({ text }: { text: string }) {
  // Incremental markdown: completed blocks (a blank line outside a fence)
  // render as markdown the moment they settle, while the unfinished tail stays
  // plain — half-parsed markdown is what used to flicker on every token.
  const { settled, tail } = useMemo(() => splitStreaming(text), [text]);
  return (
    <div className="tx-speaking">
      <p className="tx-speaking-label" role="status">
        <span className="tx-speaking-dot" aria-hidden="true" />
        говорит…
      </p>
      {settled ? (
        <div className="tx-assistant-body">
          <SettledMarkdown text={settled} />
        </div>
      ) : null}
      {tail ? <div className="tx-assistant-body tx-speaking-text">{tail}</div> : null}
    </div>
  );
});
