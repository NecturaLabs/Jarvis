import type { ActiveView, PendingFile, PendingImage, Profile } from "@/types";

const destinations: ActiveView[] = ["chat", "files", "artifacts", "sites", "memory", "voices", "usage", "install", "whitelist"];

/** What each page is called: in its heading, the tab and the sidebar. */
export const VIEW_NAMES = {
  chat: "New chat", files: "Files", artifacts: "Files", sites: "Sites", memory: "Memories", voices: "Speech",
  usage: "Usage", install: "CLI & ACP", whitelist: "Whitelist",
} as const satisfies Record<ActiveView, string>;

/** Personal paths stay in the fragment, out of HTTP requests and server logs. */
export function workspaceUrl(view: ActiveView, chat?: string, item = "", folder = "") {
  const params = new URLSearchParams();
  if (chat) params.set("chat", chat);
  if (view !== "chat") params.set("view", view === "artifacts" ? "files" : view === "voices" ? "speech" : view);
  const detail = new URLSearchParams();
  if (view === "artifacts") detail.set("folder", "artifacts");
  if (item) detail.set("item", item);
  else if (folder) {
    detail.set("folder", folder);
    if (folder === "artifacts") detail.set("browse", "1");
  }
  return "/" + (params.size ? `?${params}` : "") + (detail.size ? `#${detail}` : "");
}

export function readDestination(url: URL) {
  const key = url.searchParams.get("view");
  const requested = key === "speech" ? "voices" : destinations.find((v) => v === key) ?? "chat";
  const hash = new URLSearchParams(url.hash.slice(1));
  // Older ?view=artifacts bookmarks and the permanent folder share the same editor.
  const view = requested === "files" && hash.get("folder") === "artifacts" && !hash.has("browse")
    ? "artifacts" : requested;
  const item = (view === "files" || view === "artifacts") ? hash.get("item") || "" : "";
  const folder = view !== "files" ? "" : item ? item.split("/").slice(0, -1).join("/") : hash.get("folder") || "";
  return { view, item, folder };
}

/** The page an account gets when it asks for this one: the chat, where the page is not there for it. */
export function allowedView(view: ActiveView, who: Partial<Pick<Profile, "owner" | "local" | "sandbox">>, installer: boolean): ActiveView {
  const missing = view === "usage" || view === "whitelist" ? !who.owner || who.local
    : view === "install" ? !installer
      : (view === "files" || view === "artifacts" || view === "sites") && !who.sandbox;
  return missing ? "chat" : view;
}

export interface Draft {
  clip?: string;
  text: string;
  images: PendingImage[];
  files: PendingFile[];
}

/** Upload callbacks retain the same draft object even after switching chats. */
export class ChatDrafts {
  private entries = new Map<string | undefined, Draft>();

  open(chat?: string): Draft {
    let entry = this.entries.get(chat);
    if (!entry) {
      entry = { text: "", images: [], files: [] };
      this.entries.set(chat, entry);
    }
    return entry;
  }

  adopt(chat: string) {
    this.entries.set(chat, this.open());
    this.entries.delete(undefined);
  }

  /** A provisional ID vanished before the first turn was saved. */
  release(chat: string) {
    const entry = this.entries.get(chat);
    if (!entry) return;
    const fresh = this.entries.get(undefined);
    if (fresh && fresh !== entry && (fresh.text || fresh.images.length || fresh.files.length)) {
      this.restore(fresh, entry.text);
      fresh.images = [...entry.images, ...fresh.images];
      fresh.files = [...entry.files, ...fresh.files];
    } else {
      this.entries.set(undefined, entry);
    }
    this.entries.delete(chat);
  }

  restore(target: Draft, text: string) {
    if (text) target.text = target.text.trim() ? `${text}\n\n${target.text}` : text;
  }

  /** Notes how a file fares, in whichever draft holds it by now. */
  change(localId: string, next: Partial<PendingFile>) {
    for (const entry of this.entries.values()) {
      if (!entry.files.some((file) => file.localId === localId)) continue;
      entry.files = entry.files.map((file) => file.localId === localId ? { ...file, ...next } : file);
    }
  }

  remove(chat?: string) {
    for (const file of this.entries.get(chat)?.files ?? []) file.stop.abort();
    for (const image of this.entries.get(chat)?.images ?? []) URL.revokeObjectURL(image.url);
    this.entries.delete(chat);
  }

  clear() {
    for (const key of this.entries.keys()) this.remove(key);
  }
}

/** A preview belongs to its draft until removed or transferred to a sent message. */
export function previewImage(file: File): PendingImage {
  return { localId: crypto.randomUUID(), file, name: file.name || "image", url: URL.createObjectURL(file) };
}

/** A click on Send covers one draft and its exact set of local attachments. */
export class ImageSend {
  private readonly text: string;
  private readonly images: PendingImage[];
  private readonly files: PendingFile[];
  private readonly controller = new AbortController();

  constructor(private readonly draft: Draft) {
    this.text = draft.text;
    this.images = draft.images;
    this.files = draft.files;
  }

  matches(current: Draft) {
    return !this.controller.signal.aborted && current === this.draft &&
      current.text === this.text && current.images === this.images && current.files === this.files;
  }

  cancel() {
    this.controller.abort();
  }

  async upload(post: (file: File, signal: AbortSignal) => Promise<string>): Promise<string[] | null> {
    const ids: string[] = [];
    for (const image of this.images) {
      if (!this.matches(this.draft)) return null;
      ids.push(await post(image.file, this.controller.signal));
    }
    return this.matches(this.draft) ? ids : null;
  }
}
