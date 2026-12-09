/**
 * The message being written when the page reloads for an update: its text in sessionStorage, its
 * attached images as files in IndexedDB (too large for sessionStorage), both taken back once after
 * the reload. Storage the browser refuses (a private window, blocked site data) loses only the draft.
 */

const NOTE_KEY = "jarvis-update-draft";
const DB_NAME = "jarvis-update-draft";
const STORE = "images";
const FILES_KEY = "files";

export interface KeptDraft {
  text: string;
  files: File[];
}

type TextStore = Pick<Storage, "getItem" | "setItem" | "removeItem">;

function session(): TextStore | null {
  try {
    return globalThis.sessionStorage ?? null;
  } catch {
    return null;
  }
}

/** What sessionStorage keeps: the text, and whether images wait in IndexedDB. */
export interface DraftNote {
  text: string;
  images: boolean;
}

/** Keep the note; an empty draft leaves nothing behind. */
export function keepNote(note: DraftNote, store: TextStore | null = session()): void {
  if (!store || (!note.text.trim() && !note.images)) return;
  try {
    store.setItem(NOTE_KEY, JSON.stringify(note));
  } catch {
    // Storage full or refused: the draft is lost, the reload still happens.
  }
}

/** The kept note, once: taking it removes it. Anything else under the key reads as no draft. */
export function takeNote(store: TextStore | null = session()): DraftNote {
  const none = { text: "", images: false };
  if (!store) return none;
  try {
    const raw = store.getItem(NOTE_KEY);
    if (raw === null) return none;
    store.removeItem(NOTE_KEY);
    const note: unknown = JSON.parse(raw);
    if (typeof note !== "object" || note === null) return none;
    const { text, images } = note as Record<string, unknown>;
    return { text: typeof text === "string" ? text : "", images: images === true };
  } catch {
    return none;
  }
}

function withStore<T>(mode: IDBTransactionMode, run: (store: IDBObjectStore) => IDBRequest<T>): Promise<T | undefined> {
  return new Promise((resolve) => {
    let open: IDBOpenDBRequest;
    try {
      open = indexedDB.open(DB_NAME, 1);
    } catch {
      resolve(undefined);
      return;
    }
    open.onupgradeneeded = () => open.result.createObjectStore(STORE);
    open.onerror = () => resolve(undefined);
    open.onsuccess = () => {
      const db = open.result;
      try {
        const request = run(db.transaction(STORE, mode).objectStore(STORE));
        request.onsuccess = () => {
          db.close();
          resolve(request.result);
        };
        request.onerror = () => {
          db.close();
          resolve(undefined);
        };
      } catch {
        db.close();
        resolve(undefined);
      }
    };
  });
}

/** Keep the draft before reloading: the text, and the attached images' files. */
export async function keepDraft(text: string, files: File[]): Promise<void> {
  const stored = files.length > 0 && (await withStore("readwrite", (store) => store.put(files, FILES_KEY))) !== undefined;
  keepNote({ text, images: stored });
}

/** The kept draft, once, after the reload. IndexedDB is opened only when images were kept. */
export async function takeDraft(): Promise<KeptDraft> {
  const note = takeNote();
  if (!note.images) return { text: note.text, files: [] };
  const files = await withStore<unknown>("readonly", (store) => store.get(FILES_KEY));
  await withStore("readwrite", (store) => store.delete(FILES_KEY));
  return { text: note.text, files: Array.isArray(files) ? files.filter((file): file is File => file instanceof File) : [] };
}
