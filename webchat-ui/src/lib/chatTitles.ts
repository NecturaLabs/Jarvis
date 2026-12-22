import { chat } from "@contracts/limits.json";
import type { ChatListItem, ChatSummary } from "@/types";

/** Words on one line without invisible characters, as the server keeps a title. */
function oneLine(words: string): string {
  // What Python counts as a space and JavaScript does not, and the other way around.
  const space = (char: string) => char !== "\ufeff" && /[\s\x1c-\x1f\x85]/u.test(char);
  return words.replace(/[\p{Cc}\p{Cf}\p{Cs}]/gu, (char) => (space(char) ? " " : "")).split(/\s+/u).filter(Boolean).join(" ");
}

export function validateChatTitle(value: string): string {
  const title = oneLine(value);
  if (!title) throw new Error("Enter a chat title.");
  if (Array.from(title).length > chat.title_characters) {
    throw new Error(`Use ${chat.title_characters} characters or fewer.`);
  }
  return title;
}

const TITLE_RETRY_DELAYS = [700, 1500, 3000, 6000, 12000, 20000];

export async function waitForChatTitle(
  chat: string,
  loadChats: () => Promise<ChatSummary[]>,
  isCurrent: () => boolean,
  pause: (ms: number) => Promise<void> = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
): Promise<string | undefined> {
  for (const delay of TITLE_RETRY_DELAYS) {
    await pause(delay);
    if (!isCurrent()) return;
    try {
      const summary = (await loadChats()).find((item) => item.id === chat);
      if (!isCurrent() || !summary) return;
      if (!summary.title_pending) return summary.title;
    } catch {
      if (!isCurrent()) return;
    }
  }
}

export function canRenameChat(chat: ChatListItem | undefined): boolean {
  return Boolean(chat && !chat.unsaved);
}

export function settleChatRow(
  chats: ChatListItem[],
  id: string,
  persisted: boolean,
  recoveredTitle?: string,
): ChatListItem[] {
  if (persisted && recoveredTitle && !chats.some(row => row.id === id)) {
    return [{ id, title: recoveredTitle }, ...chats].slice(0, chat.listed);
  }
  const optimistic = chats.findIndex((row) => row.id === id && row.unsaved);
  if (optimistic < 0) return chats;
  if (!persisted) return chats.filter((_, index) => index !== optimistic);
  return chats.map((chat, index) => {
    if (index !== optimistic) return chat;
    const { unsaved: _, ...saved } = chat;
    return saved;
  });
}

/**
 * The server's chat list as the page holds it. A chat that only holds a queue (`waiting`), or whose
 * first reply still runs (`running`), has no saved turn yet, so it is an unsaved row: it cannot be
 * renamed, and it goes when the server stops listing it.
 */
export function chatRows(listed: readonly ChatSummary[]): ChatListItem[] {
  return listed.map((chat) => (chat.waiting || chat.running ? { ...chat, unsaved: true as const } : chat));
}

/**
 * The list after the page asked the server again: the server's rows, behind the page's own unsaved
 * rows (a chat just begun) the server does not list yet. A queue-only or running row the server
 * dropped is gone.
 */
export function mergeChatList(prev: readonly ChatListItem[], fresh: readonly ChatListItem[]): ChatListItem[] {
  const own = prev.filter(
    (chat) => chat.unsaved && chat.waiting === undefined && !chat.running && !fresh.some((row) => row.id === chat.id),
  );
  return [...own, ...fresh];
}

/**
 * A new chat's title before the server names it: the first words on one line, as the server lists a
 * chat that only holds a queue (its `provisional_title`, without the redaction only it can do).
 */
export function provisionalTitle(words: string): string {
  return Array.from(oneLine(words)).slice(0, chat.title_characters).join("").trimEnd() || "New chat";
}
