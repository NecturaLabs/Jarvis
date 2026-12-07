import type { ChatSummary } from "@/types";

export function validateChatTitle(value: string): string {
  const title = value.trim();
  if (!title) throw new Error("Enter a chat title.");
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
