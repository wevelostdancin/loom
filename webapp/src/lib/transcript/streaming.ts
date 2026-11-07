/** Split a streaming answer into settled markdown and the unfinished tail.
 *
 * A blank line outside an open fenced code block ends a settled block. A blank
 * line inside a fence does not: cutting there would leave an unterminated fence
 * in the settled half and render the rest of the block as plain text.
 */
export interface StreamingSplit {
  settled: string;
  tail: string;
}

export function splitStreaming(text: string): StreamingSplit {
  let inFence = false;
  let cut = -1;
  let offset = 0;
  for (const line of text.split("\n")) {
    if (line.trimStart().startsWith("```")) inFence = !inFence;
    offset += line.length + 1;
    if (!inFence && line.trim() === "") cut = offset;
  }
  if (cut <= 0 || cut >= text.length) return { settled: "", tail: text };
  return { settled: text.slice(0, cut), tail: text.slice(cut) };
}
