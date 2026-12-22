import { Folder, Gauge, MessageSquare, Palette } from "lucide-react";
import { useVisibleClock } from "@/lib/refreshable";
import { Bar } from "@/components/ui/skeleton";
import { cn } from "@/lib/utils";
import type { ChatListItem } from "@/types";

export function greeting(name: string | null, hour: number) {
  const first = name?.trim().split(/\s+/)[0];
  const personal = first && /^[\p{L}\p{M}'’-]{1,24}$/u.test(first) ? `, ${first}` : "";
  const time = hour < 12 ? "morning" : hour < 18 ? "afternoon" : "evening";
  return `Good ${time}${personal}.`;
}

/** `placeholder` is the greeting before it is known whom to greet. */
export function HomeGreeting({ name, placeholder }: { name: string | null; placeholder?: boolean }) {
  const now = useVisibleClock();
  return (
    <h2 dir="auto" className="max-w-xl text-center font-display text-[1.4rem] font-semibold tracking-[-0.025em] wrap-anywhere md:text-3xl">
      {placeholder ? <Bar className="w-64 max-w-full md:w-80" /> : greeting(name, new Date(now * 1000).getHours())}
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
export function HomePanels({ recent, onChat, onShortcut, sandbox, local, compact, placeholder = 0 }: HomeProps & {
  /** This many chats are expected, and their titles are not here yet. */
  placeholder?: number;
  sandbox: boolean;
  local: boolean;
  compact: boolean;
}) {
  const chats = recent.filter(chat => chat.title.trim() && !chat.title_pending && !chat.unsaved).slice(0, 2);
  const shortcuts: { to: Shortcut; label: string; Icon: typeof Gauge }[] = compact ? [] : [
    ...(sandbox ? [{ to: "files" as const, label: "Files", Icon: Folder }] : []),
    local ? { to: "appearance", label: "Appearance", Icon: Palette } : { to: "usage", label: "Usage and limits", Icon: Gauge },
  ];
  if (!chats.length && !placeholder && !shortcuts.length) return null;
  return (
    <div className="home-panels">
      {chats.length || placeholder ? (
        <section aria-label="Continue a chat">
          <h3>Continue a chat</h3>
          {["w-40", "w-56"].slice(0, placeholder).map(width => (
            <button type="button" key={width}><MessageSquare aria-hidden="true" /><Bar className={cn("max-w-full", width)} /></button>
          ))}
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
