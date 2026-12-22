/**
 * Settings follow the account. The server keeps what was chosen; this browser keeps a copy, so the
 * page is painted right before the account is known, and any change that has not reached the server.
 */
import { DEFAULT_PREFS, systemContrast } from "@/lib/preferences";
import type { AccessibilityPrefs } from "@/types";

/** Hands-free listening stays with the browser: turning it on here must not open a microphone elsewhere. */
export type AccountPrefs = Partial<Omit<AccessibilityPrefs, "handsFree">>;
export interface PrefsNote { subject: string; unsaved: AccountPrefs }

const NOTE_KEY = "jarvis-prefs-account";
const KEYS = (Object.keys(DEFAULT_PREFS) as (keyof AccessibilityPrefs)[])
  .filter((key): key is keyof AccountPrefs => key !== "handsFree");
let memory: PrefsNote | null = null; // for a browser that refuses storage

/** Whose settings this browser holds, and which of them the server has not taken yet. */
export function readNote(): PrefsNote | null {
  try {
    const note = JSON.parse(localStorage.getItem(NOTE_KEY) ?? "null") as PrefsNote | null;
    return note && typeof note.subject === "string" && note.unsaved ? note : memory;
  } catch {
    return memory;
  }
}

export function writeNote(note: PrefsNote): void {
  memory = note;
  try { localStorage.setItem(NOTE_KEY, JSON.stringify(note)); } catch { /* It lasts for this page. */ }
}

/** What `next` changes in `before`, of what the account keeps. */
export function changedPrefs(before: AccessibilityPrefs, next: AccessibilityPrefs): AccountPrefs {
  return Object.fromEntries(KEYS.filter((key) => before[key] !== next[key]).map((key) => [key, next[key]]));
}

/** What is left to send once the server took `sent`: a setting changed again meanwhile stays. */
export function stillUnsaved(unsaved: AccountPrefs, sent: AccountPrefs): AccountPrefs {
  return Object.fromEntries(Object.entries(unsaved).filter(([key, value]) => sent[key as keyof AccountPrefs] !== value));
}

/**
 * The settings to use now that the account is known, and what to send to it. An account that never
 * chose anything takes over what this browser had, unless that was someone else's.
 */
export function accountPrefs(
  local: AccessibilityPrefs,
  saved: AccountPrefs,
  subject: string,
  note: PrefsNote | null,
): { prefs: AccessibilityPrefs; unsaved: AccountPrefs } {
  const others = note !== null && note.subject !== subject;
  const fresh: AccessibilityPrefs = { ...DEFAULT_PREFS, highContrast: systemContrast() };
  if (Object.keys(saved).length === 0) {
    const prefs = others ? fresh : local;
    return { prefs, unsaved: changedPrefs(fresh, prefs) };
  }
  const unsaved = others || !note ? {} : note.unsaved;
  return { prefs: { ...fresh, handsFree: !others && local.handsFree, ...saved, ...unsaved }, unsaved };
}

/** Note a change this account made, to be sent. What an earlier account here left unsent is dropped. */
export function noteChange(subject: string, changed: AccountPrefs): void {
  const note = readNote();
  writeNote({ subject, unsaved: { ...(note?.subject === subject ? note.unsaved : {}), ...changed } });
}

/**
 * Send what the account has not got yet, until nothing is left. `account` is asked before each send:
 * null, or another one, ends it. A send that fails throws, and what it carried stays noted.
 */
export async function sendUnsaved(
  account: () => string | null,
  post: (body: { subject: string; preferences: AccountPrefs }) => Promise<unknown>,
): Promise<void> {
  for (;;) {
    const note = readNote();
    if (!note || note.subject !== account() || Object.keys(note.unsaved).length === 0) return;
    await post({ subject: note.subject, preferences: note.unsaved });
    const now = readNote();
    if (now?.subject === note.subject) writeNote({ ...now, unsaved: stillUnsaved(now.unsaved, note.unsaved) });
  }
}
