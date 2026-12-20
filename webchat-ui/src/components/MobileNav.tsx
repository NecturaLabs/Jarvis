import { AudioLines, Brain, FolderOpen, Gauge, Globe, MessageSquare, ShieldCheck } from "lucide-react";
import { cn } from "@/lib/utils";
import type { ActiveView } from "@/types";

interface MobileNavProps {
  activeView: ActiveView;
  showFiles: boolean;
  showOwnerTools?: boolean;
  onChangeView: (view: ActiveView) => void;
}

export function MobileNav({ activeView, showFiles, showOwnerTools, onChangeView }: MobileNavProps) {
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

  if (showOwnerTools) {
    items.push(
      { id: "whitelist", label: "Whitelist", Icon: ShieldCheck },
      { id: "usage", label: "Usage", Icon: Gauge },
    );
  }

  return (
    <nav
      aria-label="Workspace navigation"
      data-owner={showOwnerTools || undefined}
      className="mobile-nav-bar grid auto-cols-fr grid-flow-col gap-0.5 border-t border-border bg-surface/95 px-2 pt-1 pb-[max(0.35rem,env(safe-area-inset-bottom))] backdrop-blur-md md:hidden"
    >
      {items.map(({ id, label, Icon }) => {
        const active = activeView === id;
        return (
          <button
            key={id}
            data-admin={id === "whitelist" || id === "usage" || undefined}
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
