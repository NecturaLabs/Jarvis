import { Folder, Gauge, MessageSquare, Palette } from "lucide-react";
import { useVisibleClock } from "@/lib/refreshable";
import type { ChatListItem } from "@/types";

export function greeting(name: string | null, hour: number) {
  const first = name?.trim().split(/\s+/)[0];
  const personal = first && /^[\p{L}\p{M}'’-]{1,24}$/u.test(first) ? `, ${first}` : "";
  const time = hour < 12 ? "morning" : hour < 18 ? "afternoon" : "evening";
  return `Good ${time}${personal}.`;
}

export function HomeGreeting({ name }: { name: string | null }) {
  const now = useVisibleClock();
  return (
    <h2 dir="auto" className="max-w-xl text-center font-display text-[1.4rem] font-semibold tracking-[-0.025em] wrap-anywhere md:text-3xl">
      {greeting(name, new Date(now * 1000).getHours())}
    </h2>
  );
}

export type Shortcut = "files" | "usage" | "appearance";

export interface HomeProps {
  recent: ChatListItem[];
  onChat: (id: string) => void;
  onShortcut: (to: Shortcut) => void;
}

/** Under the message box: the last chats and two places people go. A phone, short of room, shows only the chats. */
export function HomePanels({ recent, onChat, onShortcut, sandbox, local, compact }: HomeProps & {
  sandbox: boolean;
  local: boolean;
  compact: boolean;
}) {
  const chats = recent.filter(chat => chat.title.trim() && !chat.title_pending && !chat.unsaved).slice(0, 2);
  const shortcuts: { to: Shortcut; label: string; Icon: typeof Gauge }[] = compact ? [] : [
    ...(sandbox ? [{ to: "files" as const, label: "Files", Icon: Folder }] : []),
    local ? { to: "appearance", label: "Appearance", Icon: Palette } : { to: "usage", label: "Usage and limits", Icon: Gauge },
  ];
  if (!chats.length && !shortcuts.length) return null;
  return (
    <div className="home-panels">
      {chats.length ? (
        <section aria-label="Continue a chat">
          <h3>Continue a chat</h3>
          {chats.map(chat => (
            <button type="button" key={chat.id} onClick={() => onChat(chat.id)} title={chat.title}>
              <MessageSquare aria-hidden="true" /><span dir="auto" className="truncate">{chat.title}</span>
            </button>
          ))}
        </section>
      ) : null}
      {shortcuts.length ? (
        <section aria-label="Quick access">
          <h3>Quick access</h3>
          {shortcuts.map(({ to, label, Icon }) => (
            <button type="button" key={to} onClick={() => onShortcut(to)}><Icon aria-hidden="true" /><span>{label}</span></button>
          ))}
        </section>
      ) : null}
    </div>
  );
}
