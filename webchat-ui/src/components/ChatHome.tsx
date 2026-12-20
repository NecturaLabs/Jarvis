import * as React from "react";
import { Accessibility, ArrowUpRight, ChevronRight, FileStack, Gauge, MessageSquare, Settings2 } from "lucide-react";
import type { ChatListItem } from "@/types";

export function greeting(name: string | null, hour: number, random: number) {
  const first = name?.trim().split(/\s+/)[0];
  const personal = first && /^[\p{L}\p{M}'’-]{1,24}$/u.test(first) ? `, ${first}` : "";
  const time = hour < 12 ? "morning" : hour < 18 ? "afternoon" : "evening";
  const greetings = [`Good ${time}`, "Good to see you", "Welcome back", "Glad you’re here"];
  return `${greetings[Math.floor(random * greetings.length)]}${personal}.`;
}

export function HomeGreeting({ name }: { name: string | null }) {
  const [message] = React.useState(() => greeting(name, new Date().getHours(), Math.random()));
  return <p dir="auto" className="home-greeting text-base font-medium text-muted-foreground">{message}</p>;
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
