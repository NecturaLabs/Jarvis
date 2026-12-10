/**
 * The message box while a person dictates into it.
 *
 * Dictated words go after what was in the box and may still change as more is heard. An edit made
 * meanwhile is kept as it is: only words said after it are added, after it.
 */
export interface Dictated {
  before: string; // what the box held before the words still shown as heard
  skip: number; // how many of the heard words that already includes
}

const wordsOf = (text: string): string[] => text.split(/\s+/).filter(Boolean);

/** The box's text once `heard` was heard. */
export function dictatedText({ before, skip }: Dictated, heard: string): string {
  const rest = wordsOf(heard).slice(skip).join(" ");
  if (!rest) return before;
  return before.trim() ? `${before.trimEnd()} ${rest}` : rest;
}

/** The dictation after the person changed the box to `text` while it showed `heard`. */
export function editedText(text: string, heard: string): Dictated {
  return { before: text, skip: wordsOf(heard).length };
}
