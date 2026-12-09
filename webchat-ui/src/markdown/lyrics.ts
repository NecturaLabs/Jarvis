/* Song lyrics and poems get one look however the model writes them. The prompt asks for a fenced
   `lyrics` block with the title after the word `lyrics`; replies that write lyrics as Markdown
   instead (section names in square brackets or bold, stanzas as quotes) are found here and turned
   into that block before parsing, so both draw the same card. */

/** Fence names drawn as a lyrics card. */
export const LYRIC_FENCES: ReadonlySet<string> = new Set(["lyrics", "lyric", "song", "poem"]);

export interface LyricStanza {
  /** The section's name ("Verse 1", "Chorus"), or "" for a stanza without one. */
  label: string;
  /** A chorus, refrain or hook: the part that comes back. */
  chorus: boolean;
  lines: string[];
}

const SECTION_WORDS =
  "(?:final |last )?(?:pre-?chorus|post-?chorus|chorus|verse|bridge|intro|outro|hook|refrain|interlude|breakdown|coda|tag|rap|spoken|instrumental|solo|drop|בית|פזמון|גשר|פתיח|סיום|מעבר|קודה)";
const END_OF_WORD = "(?![\\p{L}\\p{N}])"; // \b only knows ASCII letters, not Hebrew ones
const CHORUS = new RegExp(`^(?:final |last )?(?:chorus|refrain|hook|פזמון)${END_OF_WORD}`, "iu");

// A section name alone on its line: "[Verse 1]", "[Chorus: all]", "**[Bridge]**", "*(Verse)*",
// "**Chorus (everyone):**", "### Outro".
const BRACKET_LABEL = new RegExp(
  String.raw`^\s*(?:#{1,6}\s+)?([*_]{1,2})?\s*[[(]\s*(${SECTION_WORDS}${END_OF_WORD}[^\])\n]*?)\s*[\])]\s*:?\s*\1\s*$`,
  "iu",
);
const BOLD_LABEL = new RegExp(
  String.raw`^\s*(?:#{1,6}\s+)?(\*\*|__)\s*(${SECTION_WORDS}(?:\s+\d+)?(?:\s*\([^)\n]{1,40}\))?)\s*:?\s*\1\s*:?\s*$`,
  "iu",
);
const HEADING_LABEL = new RegExp(String.raw`^\s*#{1,6}\s+(${SECTION_WORDS}(?:\s+\d+)?(?:\s*\([^)\n]{1,40}\))?)\s*:?\s*$`, "iu");
// Inside a lyrics block any line wholly in brackets names a section ("[Instrumental break]"),
// and so does a bare section name with a colon ("Chorus:").
const ANY_BRACKET = /^\s*([*_]{1,2})?\s*\[\s*([^\]\n]{1,60}?)\s*\]\s*:?\s*\1\s*$/u;
const PLAIN_LABEL = new RegExp(String.raw`^\s*(${SECTION_WORDS}(?:\s+\d+)?(?:\s*\([^)\n]{1,40}\))?)\s*:\s*$`, "iu");

function sectionLabel(line: string): string | null {
  const found = BRACKET_LABEL.exec(line) ?? BOLD_LABEL.exec(line);
  if (found) return found[2].trim();
  const heading = HEADING_LABEL.exec(line);
  return heading ? heading[1].trim() : null;
}

/** Split a lyrics block into stanzas: a blank line or a section name starts a new one. */
export function parseLyrics(value: string): LyricStanza[] {
  const stanzas: LyricStanza[] = [];
  let current: LyricStanza | null = null;
  for (const raw of value.split("\n")) {
    const line = raw.replace(/^\s*>\s?/, "").trimEnd();
    if (!line.trim()) {
      current = null;
      continue;
    }
    const label = sectionLabel(line) ?? ANY_BRACKET.exec(line)?.[2]?.trim() ?? PLAIN_LABEL.exec(line)?.[1]?.trim() ?? null;
    if (label !== null) {
      current = { label, chorus: CHORUS.test(label), lines: [] };
      stanzas.push(current);
      continue;
    }
    if (!current) {
      current = { label: "", chorus: false, lines: [] };
      stanzas.push(current);
    }
    current.lines.push(line.trim());
  }
  return stanzas.filter((stanza) => stanza.label || stanza.lines.length);
}

/** A line that is only a sung aside: "(oh-oh)", "*(echo)*". */
export function isBackingLine(line: string): boolean {
  return /^[*_]?\(.*\)[*_]?$/u.test(line.trim());
}

/**
 * Find lyrics written as Markdown in `lines` (no code fences inside) and wrap them in a `lyrics`
 * fence, in place. Lyrics are recognised by their section names: two or more alone on their lines,
 * or one in square brackets. They run from the first section name to the end of the stanza after
 * the last one; anything before or after stays as written.
 */
export function fenceLyrics(lines: string[]): string[] {
  const labels: number[] = [];
  let bracketed = false;
  lines.forEach((line, i) => {
    if (sectionLabel(line) !== null) {
      labels.push(i);
      if (BRACKET_LABEL.test(line)) bracketed = true;
    }
  });
  if (labels.length < 2 && !(labels.length === 1 && bracketed)) return lines;
  let start = labels[0];
  let end = labels[labels.length - 1] + 1;
  while (end < lines.length && !lines[end].trim()) end++; // blank lines after the last label
  while (end < lines.length && lines[end].trim()) end++; // its stanza
  const body = lines.slice(start, end).map((line) => line.replace(/^\s*>\s?/, ""));
  // A bold or heading line just above the first section, with only blank lines between, is the title.
  let above = start - 1;
  while (above >= 0 && !lines[above].trim()) above--;
  const title = above >= 0 ? TITLE_LINE.exec(lines[above]) : null;
  if (title && (above === 0 || !lines[above - 1].trim())) start = above;
  const opening = title && start === above ? `\`\`\`lyrics ${title[2].trim()}` : "```lyrics";
  return [...lines.slice(0, start), opening, ...body, "```", ...lines.slice(end)];
}

// "**Song Title**", "### Song Title" or '**"Song Title"**' alone on its line, with no colon after it.
const TITLE_LINE = /^\s*(?:#{1,6}\s+|(\*\*|__))["“]?([^*_:\n"”]{1,80}?)["”]?\1?\s*$/u;
