import { Brain, FolderOpen, MessageSquare } from "lucide-react";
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
  ];

  return (
    <nav
      aria-label="Workspace navigation"
      className="mobile-nav-bar grid auto-cols-fr grid-flow-col border-t border-border bg-background px-1.5 pt-1 pb-[max(0.35rem,env(safe-area-inset-bottom))] md:hidden"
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
              "mobile-nav-btn flex min-h-12 flex-col items-center justify-center gap-0.5 rounded-xl px-2 py-1 text-[0.72rem] font-semibold transition-colors max-[480px]:min-h-11",
              active
                ? "bg-accent-tint text-accent-text"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            <Icon className="size-4.5" aria-hidden="true" />
            <span>{label}</span>
          </button>
        );
      })}
    </nav>
  );
}
