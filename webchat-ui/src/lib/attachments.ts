/**
 * Files of any kind on their way to the workspace: for a message, or for a folder of Files. The server
 * looks at each before it keeps it. In a sent message a file is a line of the words, which names its path.
 */
import { attachment as limits } from "@contracts/limits.json";
import { attachment as texts, service } from "@contracts/texts.json";
import { ALLOWED_IMAGE_TYPES, API, MAX_IMAGE_BYTES, MAX_IMAGES, SessionEndedError } from "@/lib/api";
import { isUnavailable, MAINTENANCE, ServiceUnavailableError } from "@/lib/connection";
import type { PendingFile } from "@/types";

export const MAX_FILES = limits.per_message;
export const TOO_MANY = texts.many.replace("{most}", String(MAX_FILES));
export const NO_FOLDERS = "Folders can’t be uploaded. Pack one as a .zip and upload that.";

/** Why the browser does not even send a file. */
export function tooLarge(file: File): string {
  return file.size > limits.bytes ? texts.large : "";
}

/** Whether the model gets to see this as a picture, beside the `images` it already has. */
export function isPicture(file: File, images: number): boolean {
  return ALLOWED_IMAGE_TYPES.has(file.type) && file.size > 0 && file.size <= MAX_IMAGE_BYTES && images < MAX_IMAGES;
}

/** The files among what was dropped, and whether a folder was, too. A folder comes as a file without bytes. */
export function dropped(data: DataTransfer): { files: File[]; hasFolder: boolean } {
  const items = Array.from(data.items ?? []).filter((item) => item.kind === "file");
  const isFolder = (item: DataTransferItem) => item.webkitGetAsEntry?.()?.isDirectory === true;
  const files = items.filter((item) => !isFolder(item)).flatMap((item) => item.getAsFile() ?? []);
  return items.length
    ? { files, hasFolder: items.some(isFolder) }
    : { files: Array.from(data.files ?? []), hasFolder: false };
}

/* --- Uploads ------------------------------------------------------------------------- */

/** What the server says of a file it kept: a `file` ID for a message, a `path` in the workspace. */
export interface Kept {
  file?: string;
  path?: string;
  name?: string;
  size?: number;
  /** What was left out of it. */
  note?: string;
}

/** The server does not take this file, however often it is sent. */
export class RefusedFileError extends Error {}

export interface UploadOptions {
  signal: AbortSignal;
  /** How much of it is sent, from 0 to 1. */
  onProgress: (sent: number) => void;
}

// The server takes one file of an account at a time.
let before: Promise<unknown> = Promise.resolve();

/** Send a file to `path` as it is, after those that wait before it. */
export function upload(path: string, file: File, options: UploadOptions): Promise<Kept> {
  const kept = before.then(() => post(path, file, options));
  before = kept.catch(() => undefined);
  return kept;
}

/** `fetch` cannot say how much of a body is sent. */
function post(path: string, file: File, { signal, onProgress }: UploadOptions): Promise<Kept> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) return reject(signal.reason);
    const request = new XMLHttpRequest();
    const stop = () => request.abort();
    signal.addEventListener("abort", stop, { once: true });
    request.upload.onprogress = ({ loaded }) => onProgress(file.size ? Math.min(loaded / file.size, 1) : 1);
    request.onabort = () => reject(signal.reason);
    request.onerror = () => reject(new ServiceUnavailableError(MAINTENANCE));
    request.onload = () => {
      try {
        resolve(answer(request.status, request.responseText));
      } catch (error) {
        reject(error);
      }
    };
    request.onloadend = () => signal.removeEventListener("abort", stop);
    request.open("POST", API + path);
    request.withCredentials = true;
    request.setRequestHeader("Content-Type", "application/octet-stream");
    request.send(file);
  });
}

/** Reads what the server says to a file, or throws why it did not keep it. */
export function answer(status: number, body: string): Kept {
  let said: Kept & { error?: string; terms?: boolean } = {};
  try {
    said = JSON.parse(body) ?? {};
  } catch { /* a proxy's own page */ }
  if (status === 200) return said;
  if (status === 401) throw new SessionEndedError("Sign in to Jarvis first.");
  if (status === 403 && said.terms) throw new SessionEndedError(service.terms_first);
  if (isUnavailable(status) && !said.error) throw new ServiceUnavailableError(MAINTENANCE);
  const words = said.error || "The file couldn’t be uploaded. Try again.";
  if ([400, 403, 409, 413, 415].includes(status)) throw new RefusedFileError(words);
  throw new Error(words);
}

export function pendingFile(file: File): PendingFile {
  return { localId: crypto.randomUUID(), file, name: file.name || "file", size: file.size, sent: 0, stop: new AbortController() };
}

/* --- In a message -------------------------------------------------------------------- */

const [OPENS, CLOSES] = texts.line.split("{path}") as [string, string];
const FOLDER = "attachments/";

/** The path that a line of a message names, if that is all it does. */
function pathOf(line: string): string {
  if (!line.startsWith(OPENS + FOLDER) || !line.endsWith(CLOSES)) return "";
  return line.slice(OPENS.length, -CLOSES.length);
}

/** A message as the server writes it down, until it says so itself. */
export function withFiles(words: string, files: { name: string }[]): string {
  const lines = files.map(({ name }) => texts.line.replace("{path}", () => FOLDER + name)).join("\n");
  return [words, lines].filter(Boolean).join("\n\n");
}

/** The words of a message and the files it names. */
export function splitFiles(text: string): { words: string; paths: string[] } {
  if (!text.includes(OPENS + FOLDER)) return { words: text, paths: [] };
  const lines = text.split("\n");
  const paths = lines.map(pathOf).filter(Boolean);
  if (!paths.length) return { words: text, paths };
  const words = lines.filter((line) => !pathOf(line)).join("\n").replace(/\n{3,}/g, "\n\n").trim();
  return { words, paths };
}

/** The same in one line: for a list, a name or a screen reader. */
export function plainWords(text: string): string {
  const { words, paths } = splitFiles(text);
  return [words, paths.map(fileName).join(", ")].filter(Boolean).join(" · ");
}

export function fileName(path: string): string {
  return path.slice(path.lastIndexOf("/") + 1);
}
