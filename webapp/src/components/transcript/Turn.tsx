import { memo, useMemo } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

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
 * while the stream does; the settled message replaces it.
 *
 * Plain text, not markdown: re-parsing the whole draft on every token is the
 * other half of the streaming lag, and half-parsed markdown flickers anyway.
 * The settled message is rendered as markdown. */
export const Speaking = memo(function Speaking({ text }: { text: string }) {
  // Incremental markdown: completed blocks (split by a blank line) render as
  // markdown the moment they settle, while the unfinished tail stays plain —
  // half-parsed markdown is what used to flicker on every token.
  const { settled, tail } = useMemo(() => {
    const cut = text.lastIndexOf("\n\n");
    return cut === -1
      ? { settled: "", tail: text }
      : { settled: text.slice(0, cut + 2), tail: text.slice(cut + 2) };
  }, [text]);
  return (
    <div className="tx-speaking">
      <p className="tx-speaking-label" role="status">
        <span className="tx-speaking-dot" aria-hidden="true" />
        говорит…
      </p>
      {settled ? (
        <div className="tx-assistant-body">
          <ReactMarkdown remarkPlugins={[remarkGfm]}>{settled}</ReactMarkdown>
        </div>
      ) : null}
      {tail ? <div className="tx-assistant-body tx-speaking-text">{tail}</div> : null}
    </div>
  );
});
