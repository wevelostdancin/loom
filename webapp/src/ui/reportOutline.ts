/**
 * Report outline: a tiny line-based Markdown heading parser.
 *
 * The report TOC and the per-section copy action need stable anchors and the
 * raw source of each section. `react-markdown` gives us rendered nodes, not the
 * source slices, so this module walks the Markdown line by line — no regular
 * expressions — and skips fenced code so `# comment` inside a shell block is
 * never mistaken for a heading. Setext headings are intentionally ignored.
 */

export interface ReportSection {
  /** Stable DOM id; assigned in source order. */
  id: string;
  level: number;
  text: string;
  /** 1-based line of the heading, matching the `position` react-markdown emits. */
  line: number;
  /** 1-based last line of the section body. */
  endLine: number;
  /** Heading plus body, used by "copy section". */
  markdown: string;
}

interface Heading {
  level: number;
  text: string;
  /** 0-based line index. */
  index: number;
}

/** A fence opener/closer is three or more backticks or tildes. */
function fenceChar(line: string): string | null {
  const trimmed = line.trimStart();
  const char = trimmed.charAt(0);
  if (char !== "`" && char !== "~") return null;
  let run = 0;
  while (trimmed.charAt(run) === char) run += 1;
  return run >= 3 ? char : null;
}

/** ATX heading (`## text`), with an optional closing hash sequence. */
function headingText(line: string): { level: number; text: string } | null {
  let level = 0;
  while (line.charAt(level) === "#") level += 1;
  if (level === 0 || level > 6) return null;
  const space = line.charAt(level);
  if (space !== " " && space !== "\t") return null;

  let text = line.slice(level).trim();
  let end = text.length;
  while (end > 0 && text.charAt(end - 1) === "#") end -= 1;
  if (end < text.length) {
    const before = text.charAt(end - 1);
    if (before === " " || before === "\t") text = text.slice(0, end).trim();
  }
  if (!text) return null;
  return { level, text };
}

export function parseReportOutline(source: string): ReportSection[] {
  if (!source.trim()) return [];

  const normalized = source.split("\r\n").join("\n").split("\r").join("\n");
  const lines = normalized.split("\n");
  const headings: Heading[] = [];
  let fence: string | null = null;

  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index] ?? "";

    const marker = fenceChar(line);
    if (fence) {
      if (marker === fence) fence = null;
      continue;
    }
    if (marker) {
      fence = marker;
      continue;
    }

    // Four-space indentation is an indented code block, not a heading.
    const indent = line.length - line.trimStart().length;
    if (indent > 3) continue;

    const heading = headingText(line);
    if (heading) headings.push({ ...heading, index });
  }

  return headings.map((heading, position) => {
    const next = headings.slice(position + 1).find((candidate) => candidate.level <= heading.level);
    const endIndex = next ? next.index - 1 : lines.length - 1;
    return {
      id: `report-section-${position + 1}`,
      level: heading.level,
      text: heading.text,
      line: heading.index + 1,
      endLine: endIndex + 1,
      markdown: lines
        .slice(heading.index, endIndex + 1)
        .join("\n")
        .trim(),
    };
  });
}
