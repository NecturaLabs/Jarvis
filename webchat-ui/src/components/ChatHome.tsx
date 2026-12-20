import { useVisibleClock } from "@/lib/refreshable";
import { Accessibility, ArrowUpRight, ChevronRight, FileStack, Gauge, MessageSquare, Settings2 } from "lucide-react";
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

export interface HomeProps {
  recent: ChatListItem[];
  onChat: (id: string) => void;
  onShortcut: (destination: "artifacts" | "usage" | "settings" | "accessibility") => void;
}

export function HomePanels({ recent, sandbox, local, onChat, onShortcut }: HomeProps & {
  sandbox: boolean;
  local: boolean;
}) {
  const chats = recent.filter(chat => chat.title.trim() && !chat.title_pending && !chat.unsaved).slice(0, 2);
  const actions: { label: string; id: Parameters<HomeProps["onShortcut"]>[0]; icon: typeof FileStack }[] = [
    sandbox ? { label: "Artifacts", id: "artifacts", icon: FileStack }
      : { label: "Profile settings", id: "settings", icon: Settings2 },
    local ? { label: "Accessibility", id: "accessibility", icon: Accessibility }
      : { label: "Usage and limits", id: "usage", icon: Gauge },
  ];

  return (
    <div className="home-panels" data-recent={chats.length > 0 || undefined}>
      {chats.length > 0 && (
        <section aria-label="Continue a chat">
          <h3>Continue a chat</h3>
          {chats.map(chat => (
            <button type="button" key={chat.id} onClick={() => onChat(chat.id)} title={chat.title}>
              <MessageSquare aria-hidden="true" />
              <span dir="auto" className="truncate">{chat.title}</span>
              <ArrowUpRight aria-hidden="true" />
            </button>
          ))}
        </section>
      )}
      <section aria-label="Quick access">
        <h3>Quick access</h3>
        {actions.map(({ label, id, icon: Icon }) => (
          <button type="button" key={id} onClick={() => onShortcut(id)}>
            <Icon aria-hidden="true" />
            <span>{label}</span>
            <ChevronRight aria-hidden="true" />
          </button>
        ))}
      </section>
    </div>
  );
}
