import { AudioLines, Brain, FolderOpen, Gauge, Globe, MessageSquare, ShieldCheck } from "lucide-react";
import { cn } from "@/lib/utils";
import type { ActiveView, Profile } from "@/types";

interface MobileNavProps {
  activeView: ActiveView;
  showFiles: boolean;
  onChangeView: (view: ActiveView) => void;
}

export function MobileNav({ activeView, showFiles, onChangeView }: MobileNavProps) {
  const items: { id: ActiveView; label: string; Icon: typeof MessageSquare }[] = [
    { id: "chat", label: "Chat", Icon: MessageSquare },
    ...(showFiles
      ? [
          { id: "files" as const, label: "Files", Icon: FolderOpen },
          { id: "sites" as const, label: "Sites", Icon: Globe },
        ]
      : []),
    { id: "memory", label: "Memory", Icon: Brain },
    { id: "voices", label: "Speech", Icon: AudioLines },
  ];

  return (
    <nav
      aria-label="Workspace navigation"
      className="mobile-nav-bar grid auto-cols-fr grid-flow-col gap-0.5 border-t border-border bg-surface/95 px-2 pt-1 pb-[max(0.35rem,env(safe-area-inset-bottom))] backdrop-blur-md md:hidden"
    >
      {items.map(({ id, label, Icon }) => {
        const active = activeView === id;
        return (
          <button
            key={id}
            type="button"
            aria-current={active ? "page" : undefined}
            onClick={() => onChangeView(id)}
            className={cn(
              // One fill behind the whole current tab, icon and label, as the desktop header's tabs.
              "mobile-nav-btn flex min-h-11 flex-col items-center justify-center gap-1 rounded-xl px-1 py-1.5 text-[11px] leading-none tracking-[-0.005em] transition-colors active:scale-[0.97]",
              active
                ? "bg-active font-semibold text-foreground"
                : "font-medium text-muted-foreground hover:bg-hover hover:text-foreground",
            )}
          >
            <Icon
              className={cn("mobile-nav-icon size-[19px]", active ? "stroke-[2.3]" : "stroke-[1.8]")}
              aria-hidden="true"
            />
            <span className="truncate">{label}</span>
          </button>
        );
      })}
    </nav>
  );
}

export function MobileOwnerTools({ profile, onChangeView }: {
  profile: Pick<Profile, "owner" | "local">;
  onChangeView: MobileNavProps["onChangeView"];
}) {
  if (!profile.owner || profile.local) return null;
  return (
    <nav aria-label="Owner tools" className="grid grid-cols-2 gap-1 md:hidden">
      {([
        ["whitelist", "Whitelist", ShieldCheck],
        ["usage", "Usage", Gauge],
      ] as const).map(([view, label, Icon]) => (
        <button key={view} type="button" onClick={() => onChangeView(view)}
          className="flex min-h-11 items-center gap-2 rounded-lg border border-border bg-subtle px-2.5 text-xs font-medium text-foreground hover:bg-hover active:bg-active">
          <Icon className="size-3.5 shrink-0" aria-hidden="true" />
          {label}
        </button>
      ))}
    </nav>
  );
}
