/**
 * The message being written when the page reloads for an update: its text in sessionStorage, its
 * attached images as files in IndexedDB (too large for sessionStorage), both taken back once after
 * the reload. Storage the browser refuses (a private window, blocked site data) loses only the draft.
 */

const NOTE_KEY = "jarvis-update-draft";
const DB_NAME = "jarvis-update-draft";
const STORE = "images";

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

/** What sessionStorage keeps: the text, and the IndexedDB key its images wait under, if any. */
export interface DraftNote {
  text: string;
  images: string | null;
}

/** Keep the note; an empty draft leaves nothing behind. */
export function keepNote(note: DraftNote, store: TextStore | null = session(), scope = ""): void {
  if (!store || (!note.text.trim() && !note.images)) return;
  try {
    store.setItem(NOTE_KEY, JSON.stringify({ ...note, scope }));
  } catch {
    // Storage full or refused: the draft is lost, the reload still happens.
  }
}

/** The kept note, once: taking it removes it. Anything else under the key reads as no draft. */
export function takeNote(store: TextStore | null = session(), scope = ""): DraftNote {
  const none = { text: "", images: null };
  if (!store) return none;
  try {
    const raw = store.getItem(NOTE_KEY);
    if (raw === null) return none;
    store.removeItem(NOTE_KEY);
    const note: unknown = JSON.parse(raw);
    if (typeof note !== "object" || note === null) return none;
    if (((note as Record<string, unknown>).scope ?? "") !== scope) return none;
    const { text, images } = note as Record<string, unknown>;
    return { text: typeof text === "string" ? text : "", images: typeof images === "string" && images ? images : null };
  } catch {
    return none;
  }
}

/** Whether the page may take the draft back: signed in, terms agreed, no reply running. */
export function draftRestorable(profile: { name: string | null; consented?: boolean } | null, busy: boolean): boolean {
  return Boolean(profile?.name && profile.consented && !busy);
}

/** Images older than this were left by a tab that closed before taking them back. */
const STALE_MS = 60 * 60 * 1000;

interface StoredImages {
  files: File[];
  at: number;
}

/**
 * Run one request on the image store and wait for its transaction to commit (a write is durable
 * only then). Storage the browser refuses, or one that never answers, gives `undefined`.
 */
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
    open.onblocked = () => resolve(undefined);
    open.onsuccess = () => {
      const db = open.result;
      try {
        const tx = db.transaction(STORE, mode);
        const request = run(tx.objectStore(STORE));
        tx.oncomplete = () => {
          db.close();
          resolve(request.result);
        };
        tx.onerror = tx.onabort = () => {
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

/** Wait for `work`, but no longer than `ms`: a Reload button must always reload. */
export function withDeadline(work: Promise<unknown>, ms: number): Promise<void> {
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, ms);
    void work.finally(() => {
      clearTimeout(timer);
      resolve();
    });
  });
}

/** Keep the draft before reloading: the text, and the attached images' files under this tab's own key. */
export async function keepDraft(text: string, files: File[], scope: string): Promise<void> {
  let images: string | null = null;
  if (files.length) {
    const key = crypto.randomUUID();
    const stored: StoredImages = { files, at: Date.now() };
    if ((await withStore("readwrite", (store) => store.put(stored, key))) !== undefined) images = key;
  }
  keepNote({ text, images }, session(), scope);
}

/**
 * The kept draft, once, after the reload. IndexedDB is opened only when images were kept; taking
 * them also clears images other tabs left behind over an hour ago.
 */
export async function takeDraft(scope: string): Promise<KeptDraft> {
  const note = takeNote(session(), scope);
  if (!note.images) return { text: note.text, files: [] };
  const key = note.images;
  const stored = await withStore<unknown>("readonly", (store) => store.get(key));
  await withStore("readwrite", (store) => {
    store.delete(key);
    const cursor = store.openCursor();
    cursor.onsuccess = () => {
      const at = cursor.result?.value?.at;
      if (cursor.result && (typeof at !== "number" || Date.now() - at > STALE_MS)) cursor.result.delete();
      cursor.result?.continue();
    };
    return cursor;
  });
  const files = (stored as Partial<StoredImages> | undefined)?.files;
  return { text: note.text, files: Array.isArray(files) ? files.filter((file): file is File => file instanceof File) : [] };
}
