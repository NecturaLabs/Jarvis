import { AudioLines, Brain, FolderOpen, MessageSquare } from "lucide-react";
import { cn } from "@/lib/utils";
import type { ActiveView } from "@/types";

interface MobileNavProps {
  activeView: ActiveView;
  showFiles: boolean;
  onChangeView: (view: ActiveView) => void;
}

export function MobileNav({ activeView, showFiles, onChangeView }: MobileNavProps) {
  const items: { id: ActiveView; label: string; Icon: typeof MessageSquare }[] = [
    { id: "chat", label: "Chat", Icon: MessageSquare },
    ...(showFiles ? [{ id: "files" as const, label: "Files", Icon: FolderOpen }] : []),
    { id: "memory", label: "Memory", Icon: Brain },
    { id: "voices", label: "Voices", Icon: AudioLines },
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
              "mobile-nav-btn group flex min-h-11 flex-col items-center justify-center gap-0.5 rounded-xl px-1 py-0.5 text-[10.5px] leading-none tracking-[-0.005em] transition-colors active:scale-[0.97]",
              active
                ? "font-semibold text-foreground"
                : "font-medium text-muted-foreground hover:text-foreground",
            )}
          >
            <span
              className={cn(
                "mobile-nav-pill inline-flex h-6 w-11 items-center justify-center rounded-full transition-colors",
                active
                  ? "bg-accent-tint text-accent-text"
                  : "bg-transparent group-hover:bg-hover",
              )}
            >
              <Icon
                className={cn("size-[17px] transition-transform", active && "stroke-[2.2]")}
                aria-hidden="true"
              />
            </span>
            <span className="truncate">{label}</span>
          </button>
        );
      })}
    </nav>
  );
}
