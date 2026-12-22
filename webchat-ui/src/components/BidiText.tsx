import { Fragment } from "react";

const RTL = /[\u0591-\u07FF\uFB1D-\uFDFD\uFE70-\uFEFC]/;
const SIGN = "[-−+±~≈<>≤≥]";
/** A Hebrew prefix joined to a Latin word or a number: the "ב-" of "ב-React". */
const PREFIX = new RegExp(`^[\\u05d0-\\u05ea]{1,3}[-\\u05be](?=${SIGN}?[\\d\\p{Script=Latin}])`, "u");
const NUMBER = new RegExp(`^${SIGN}?\\d[\\d.,:]*(?:[-–]\\d[\\d.,:]*)?$`);
const STARTS_NUMBER = new RegExp(`^${SIGN}?\\d`);
const U = "(?:[kMG]?Wh?|k?VA|m?Ah?|[mk]?V|[kMG]?Hz|dB[Am]?|[KkMGT]i?B|[KkMG]bps|mmHg|[cdkmnµμ]?m|[kmµμ]?g|lb|oz|[cdm]?[lL]|[hkM]?Pa|bar|psi|k?N|Nm|k?J|k?cal|[kM]?Ω|mol|lm|lx|ms|s|sec|min|h|hr|fps|rpm|px|pt|r?em|ft|mi|mph|TPS)";
const UNIT = new RegExp(`^(?:°[CFK]?|%|${U}[²³]?(?:[/·]${U}[²³]?)*)$`, "u");
const OPENING = "([{\"'“‘«";
const CLOSING = ")]}\"'”’»,.;:!?…";
/** The longest piece kept on one line; a longer one may wrap. */
const WHOLE = 24;

export interface BidiPart {
  text: string;
  /** `run`: read left to right on its own. `word`: only kept whole. */
  kind: "plain" | "word" | "run";
  prefix?: string;
  /** Its place among the words and spaces of the text, which joining two of them does not move. */
  at: number;
}

/** The direction the letters before a point were written in. */
export type Flow = "rtl" | "ltr";

export const isRtl = (text: string) => RTL.test(text);

/** Splits off the brackets and punctuation around a word. */
function bare(word: string): [string, string, string] {
  let from = 0;
  let to = word.length;
  while (from < to && OPENING.includes(word[from])) from += 1;
  while (to > from && CLOSING.includes(word[to - 1])) to -= 1;
  return [word.slice(0, from), word.slice(from, to), word.slice(to)];
}

/** Leaves the punctuation that ends a stretch outside it, but not a bracket or quote opened inside it. */
function trimmed(run: string): string {
  const count = new Map<string, number>();
  for (const char of run) count.set(char, (count.get(char) ?? 0) + 1);
  const of = (char: string) => count.get(char) ?? 0;
  let end = run.length;
  while (end > 0 && CLOSING.includes(run[end - 1])) {
    const mark = run[end - 1];
    const opener = { ")": "(", "]": "[", "}": "{" }[mark];
    if (opener ? of(opener) >= of(mark) : mark === '"' && of(mark) % 2 === 0) break;
    count.set(mark, of(mark) - 1);
    end -= 1;
  }
  return run.slice(0, end);
}

/**
 * The words and spaces of right-to-left text, with the pieces a browser would put in the wrong order
 * marked. A number is written left to right, but nothing ties it to a unit, a sign or a file's ending
 * after it, so "35 °C" shows as "C° 35". After a Latin word the browser has the order right by itself.
 *
 * `flow` is the direction the text before this one ended in. The last word of a `growing` text joins
 * nothing yet: it may still turn into another word.
 */
export function readBidi(text: string, { flow = "rtl", growing = false }: { flow?: Flow; growing?: boolean } = {}): { parts: BidiPart[]; flow: Flow } {
  const words = text.split(/(\s+)/);
  const last = words.length - (growing ? 2 : 1);
  const arabic = /\p{Script=Arabic}/u.test(text);
  const sameLine = (space: string) => !space.includes("\n");
  const parts: BidiPart[] = [];
  const add = (kind: BidiPart["kind"], piece: string, at: number, prefix?: string) => {
    if (piece) parts.push({ kind, text: piece, at, ...(prefix ? { prefix } : {}) });
  };
  for (let i = 0; i < words.length; i += 1) {
    if (i % 2) {
      if (!sameLine(words[i])) flow = "rtl"; // each line stands on its own
      add("plain", words[i], i);
      continue;
    }
    const [open, core, close] = bare(words[i]);
    const prefix = core.match(PREFIX)?.[0] ?? "";
    const rest = core.slice(prefix.length);
    if (prefix) flow = "rtl";
    const [unitOpen, unit] = i + 2 <= last ? bare(words[i + 2]) : ["", ""];
    const joined = !close && !unitOpen && words[i + 1]?.length === 1 && sameLine(words[i + 1]) && NUMBER.test(rest) && UNIT.test(unit);
    const letters = /\p{L}/u.test(rest) || (joined && /\p{L}/u.test(unit));
    // "3D" and "2024" are in order as they are: only what stands between number and letter moves.
    const moves = joined || /\d–\d|°/.test(rest) || !/^\d/.test(rest) || (letters && /[^\p{L}\d]/u.test(rest)) || (arabic && /\d[-/]\d/.test(rest));
    if (flow === "rtl" && STARTS_NUMBER.test(rest) && !RTL.test(rest) && moves) {
      let end = joined ? i + 2 : i;
      // Once Latin letters have begun, the line goes on left to right up to the next letter that does not.
      for (let next = end + 2; letters && next <= last && sameLine(words[next - 1]) && !RTL.test(words[next]); next += 2) {
        if (/[,;]$/.test(words[next - 2]) && STARTS_NUMBER.test(bare(words[next])[1])) break; // a list of figures
        if (/[\p{L}\d]/u.test(words[next])) end = next;
      }
      const whole = rest + close + words.slice(i + 1, end + 1).join("");
      const run = trimmed(whole);
      add("plain", open, i);
      add("run", run, i, prefix);
      add("plain", whole.slice(run.length), i);
      i = end;
      continue;
    }
    if (prefix && core.length <= WHOLE && !RTL.test(rest)) {
      add("plain", open, i);
      add("word", core + close, i);
    } else add("plain", words[i], i);
    const inside = core.match(/\p{L}/gu);
    if (inside) flow = RTL.test(inside[inside.length - 1]) ? "rtl" : "ltr";
  }
  return { parts, flow };
}

export const bidiWords = (text: string) => readBidi(text).parts;

/** Joins what needs no element of its own, so a long text stays a few nodes. */
export function joinPlain(parts: BidiPart[]): BidiPart[] {
  const joined: BidiPart[] = [];
  for (const part of parts) {
    const last = joined[joined.length - 1];
    if (part.kind === "plain" && last?.kind === "plain") joined[joined.length - 1] = { ...last, text: last.text + part.text };
    else joined.push(part);
  }
  return joined;
}

export function BidiPiece({ part }: { part: BidiPart }) {
  if (part.kind === "plain") return part.text;
  const whole = (part.prefix ?? "").length + part.text.length <= WHOLE ? "whitespace-nowrap" : undefined;
  if (part.kind === "word") return <span className={whole}>{part.text}</span>;
  return <span className={whole}>{part.prefix}<bdi dir="ltr">{part.text}</bdi></span>;
}

/** Words that may be Hebrew or Arabic, with their numbers in the right order. */
export function BidiText({ text }: { text: string }) {
  if (!isRtl(text)) return text;
  return joinPlain(bidiWords(text)).map((part, i) => <Fragment key={i}><BidiPiece part={part} /></Fragment>);
}
