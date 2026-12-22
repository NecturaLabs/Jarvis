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

export interface HomeProps {
  recent: ChatListItem[];
  onChat: (id: string) => void;
}

/** The last chats, on screens narrow enough that the sidebar listing them is a drawer. */
export function HomePanels({ recent, onChat }: HomeProps) {
  const chats = recent.filter(chat => chat.title.trim() && !chat.title_pending && !chat.unsaved).slice(0, 2);
  if (!chats.length) return null;
  return (
    <section aria-label="Recent chats" className="home-panels lg:hidden">
      <h3>Recent chats</h3>
      {chats.map(chat => (
        <button type="button" key={chat.id} onClick={() => onChat(chat.id)} title={chat.title}>
          <span dir="auto" className="truncate">{chat.title}</span>
        </button>
      ))}
    </section>
  );
}
