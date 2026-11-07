/**
 * Collapsed preview of a reasoning block (the DSH disclosure shape).
 *
 * A streaming reasoning block must not move the thread: the collapsed row is
 * one fixed-height line whose text advances only when a paragraph boundary is
 * crossed, never per token. The settled row keeps the first line of the whole
 * reasoning so the thread still reads back.
 */

/** The first line of a text block, without its newline. */
export function firstLine(text: string): string {
  const newline = text.indexOf("\n");
  return newline === -1 ? text : text.slice(0, newline);
}

/**
 * First line of the last paragraph whose first line has completed.
 *
 * A live stream advances only when a paragraph boundary is crossed and the new
 * paragraph's first line ends; until that newline arrives the row keeps the
 * previous paragraph, so the preview never flickers per token.
 */
export function latestCompletedParagraphFirstLine(text: string): string {
  let summary = "";
  let paragraphStart = 0;
  const separator = /\r?\n(?:[\t ]*\r?\n)+/g;
  while (true) {
    const nextParagraph = separator.exec(text);
    const paragraphEnd =
      nextParagraph === null ? text.length : nextParagraph.index + nextParagraph[0].indexOf("\n");
    const newline = text.indexOf("\n", paragraphStart);
    if (newline !== -1 && newline <= paragraphEnd) {
      const candidate = text.slice(paragraphStart, newline).trim();
      if (candidate !== "") summary = candidate;
    }
    if (nextParagraph === null) return summary;
    paragraphStart = nextParagraph.index + nextParagraph[0].length;
  }
}

/**
 * The collapsed one-liner for a reasoning block.
 *
 * @param text - complete or streaming reasoning.
 * @param running - whether this block is the streaming tail.
 * @returns the preview line, or an empty string when no complete line exists.
 */
export function reasoningPreview(text: string, running: boolean): string {
  const source = running ? latestCompletedParagraphFirstLine(text) : firstLine(text);
  // The preview is plain text: Markdown emphasis markers are noise here.
  return source.replaceAll("**", "").trim();
}
