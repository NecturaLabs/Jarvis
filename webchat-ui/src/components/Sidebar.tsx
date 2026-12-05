import * as React from "react";
import {
  Accessibility,
  Activity,
  Contrast,
  Link2,
  LogOut,
  Moon,
  Plus,
  Settings,
  ShieldCheck,
  Sun,
  Trash2,
  X,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { cn } from "@/lib/utils";
import type { ChatSummary, Profile, ThemeMode } from "@/types";

interface SidebarProps {
  profile: Profile;
  chats: ChatSummary[];
  activeChatId?: string;
  liveChatId?: string;
  busy: boolean;
  drawerOpen: boolean;
  theme: ThemeMode;
  onCloseDrawer: () => void;
  onNewChat: () => void;
  onOpenChat: (id: string) => void;
  onRequestDeleteChats: (ids: string[], title?: string) => void;
  onOpenSettings: () => void;
  onOpenConnections: () => void;
  onOpenWhitelist: () => void;
  onOpenAccessibility: () => void;
  onOpenDiagnostics: () => void;
  onCycleTheme: () => void;
  onLogout: () => void;
}

const THEME_LABEL: Record<ThemeMode, string> = {
  system: "Theme: System",
  dark: "Theme: Dark",
  light: "Theme: Light",
};

export function Sidebar({
  profile,
  chats,
  activeChatId,
  liveChatId,
  busy,
  drawerOpen,
  theme,
  onCloseDrawer,
  onNewChat,
  onOpenChat,
  onRequestDeleteChats,
  onOpenSettings,
  onOpenConnections,
  onOpenWhitelist,
  onOpenAccessibility,
  onOpenDiagnostics,
  onCycleTheme,
  onLogout,
}: SidebarProps) {
  const [selecting, setSelecting] = React.useState(false);
  const [selectedIds, setSelectedIds] = React.useState<Set<string>>(() => new Set());
  const [avatarFailed, setAvatarFailed] = React.useState(false);
  const drawerRef = React.useRef<HTMLElement | null>(null);
  const closeBtnRef = React.useRef<HTMLButtonElement | null>(null);
  const restoreFocusRef = React.useRef<HTMLElement | null>(null);

  React.useEffect(() => {
    if (!drawerOpen) return;
    restoreFocusRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    closeBtnRef.current?.focus({ preventScroll: true });

    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== "Tab") return;
      const drawer = drawerRef.current;
      if (!drawer) return;
      const focusables = Array.from(
        drawer.querySelectorAll<HTMLElement>(
          "a[href], button:not([disabled]), input:not([disabled]), [tabindex]:not([tabindex='-1'])",
        ),
      ).filter((el) => el.offsetParent !== null);
      if (!focusables.length) return;
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      if (e.shiftKey) {
        if (document.activeElement === first || !drawer.contains(document.activeElement)) {
          e.preventDefault();
          last.focus();
        }
      } else if (document.activeElement === last || !drawer.contains(document.activeElement)) {
        e.preventDefault();
        first.focus();
      }
    };

    const mq = window.matchMedia("(min-width: 768px)");
    const onDesktop = (e: MediaQueryListEvent) => {
      if (e.matches) onCloseDrawer();
    };
    window.addEventListener("keydown", onKeyDown);
    mq.addEventListener("change", onDesktop);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      mq.removeEventListener("change", onDesktop);
      const prev = restoreFocusRef.current;
      if (prev && document.contains(prev)) prev.focus({ preventScroll: true });
    };
  }, [drawerOpen, onCloseDrawer]);

  React.useEffect(() => {
    setAvatarFailed(false);
  }, [profile.avatar]);

  React.useEffect(() => {
    if (!chats.length && selecting) {
      setSelecting(false);
      setSelectedIds(new Set());
    } else {
      setSelectedIds((prev) => {
        const next = new Set<string>();
        const valid = new Set(chats.map((c) => c.id));
        for (const id of prev) if (valid.has(id)) next.add(id);
        return next.size === prev.size ? prev : next;
      });
    }
  }, [chats, selecting]);

  const toggleSelectId = (id: string) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const toggleAll = () => {
    if (selectedIds.size === chats.length) setSelectedIds(new Set());
    else setSelectedIds(new Set(chats.map((c) => c.id)));
  };

  const ThemeIcon = theme === "dark" ? Moon : theme === "light" ? Sun : Contrast;
  const initial = (Array.from(profile.name || "J")[0] || "J").toUpperCase();
  const roleLabel = profile.owner ? "Owner" : profile.local ? "Local preview" : "Tester";
  const hasLoginProviders = Boolean(profile.login?.discord || profile.login?.google);
  const showConnections = Boolean(
    profile.sandbox && (profile.spotify !== false || hasLoginProviders),
  );
  const showWhitelist = Boolean(profile.owner && !profile.local);

  return (
    <>
      {drawerOpen ? (
        <div
          className="fixed inset-0 z-30 bg-[var(--scrim)] md:hidden"
          onClick={onCloseDrawer}
          aria-hidden="true"
        />
      ) : null}

      <aside
        ref={drawerRef}
        role={drawerOpen ? "dialog" : undefined}
        aria-modal={drawerOpen ? true : undefined}
        aria-label="Navigation and chat history"
        className={cn(
          "flex min-h-0 flex-col gap-2.5 bg-background px-3 py-3 pb-[max(0.8rem,env(safe-area-inset-bottom))]",
          // Mobile off-canvas drawer
          "fixed inset-y-0 left-0 z-40 w-[min(19.5rem,86vw)] max-h-dvh border-r border-border transition-transform duration-200 ease-out",
          drawerOpen
            ? "translate-x-0 max-md:shadow-dialog"
            : "-translate-x-full pointer-events-none invisible",
          // Desktop persistent rail (explicitly flat, zero shadow)
          "md:static md:z-auto md:w-auto md:translate-x-0 md:border-r-0 md:shadow-none md:pointer-events-auto md:visible",
        )}
      >
        <div className="flex min-h-10 items-center justify-between gap-2 px-1">
          <a
            href="/"
            onClick={(e) => {
              e.preventDefault();
              onNewChat();
            }}
            className="inline-flex items-center gap-2 font-display text-base font-semibold tracking-[-0.02em] text-foreground no-underline"
          >
            <img src="/mark.svg" alt="" width={28} height={28} className="block shrink-0" />
            <span translate="no">Jarvis</span>
          </a>
          <div className="flex items-center gap-1.5">
            {profile.local ? <Badge variant="accent">Local</Badge> : null}
            <Button
              ref={closeBtnRef}
              variant="ghost"
              size="icon-touch"
              onClick={onCloseDrawer}
              aria-label="Close menu"
              className="md:hidden"
            >
              <X className="size-4.5" aria-hidden="true" />
            </Button>
          </div>
        </div>

        <button
          type="button"
          onClick={onNewChat}
          className="flex min-h-10 w-full items-center gap-2 rounded-xl border border-border bg-surface px-3 text-sm font-semibold text-foreground transition-colors hover:border-border-strong hover:bg-hover active:bg-active"
        >
          <Plus className="size-4 text-muted-foreground" aria-hidden="true" />
          <span>New chat</span>
        </button>

        <div className="flex min-h-0 flex-1 flex-col gap-1">
          <div className="flex items-center justify-between gap-2 px-1 pt-1">
            <h2 id="history-label" className="text-xs font-semibold text-muted-foreground">
              Recent chats
            </h2>
            {chats.length > 0 ? (
              <button
                type="button"
                aria-pressed={selecting}
                onClick={() => {
                  setSelecting((s) => !s);
                  setSelectedIds(new Set());
                }}
                className={cn(
                  "min-h-7 rounded-md px-2 text-xs font-semibold transition-colors hover:bg-hover",
                  selecting ? "text-accent-text" : "text-muted-foreground hover:text-foreground",
                )}
              >
                {selecting ? "Done" : "Select"}
              </button>
            ) : null}
          </div>

          <nav
            aria-labelledby="history-label"
            className="flex min-h-0 flex-1 flex-col gap-0.5 overflow-y-auto overscroll-contain pr-0.5"
          >
            {chats.length === 0 ? (
              <p className="px-2 py-1 text-xs text-muted-foreground">
                Your conversations will appear here.
              </p>
            ) : (
              chats.map((chat) => {
                const isActive = chat.id === activeChatId;
                const isLive = Boolean(liveChatId && chat.id === liveChatId);
                const isChecked = selectedIds.has(chat.id);
                return (
                  <div
                    key={chat.id}
                    className={cn(
                      "group flex min-w-0 items-center gap-1 rounded-lg transition-colors",
                      isChecked
                        ? "bg-accent-tint"
                        : isActive
                          ? "bg-active"
                          : "hover:bg-hover",
                    )}
                  >
                    {selecting ? (
                      <div className="pl-2">
                        <Checkbox
                          checked={isChecked}
                          onCheckedChange={() => toggleSelectId(chat.id)}
                          aria-label={`Select “${chat.title}”`}
                        />
                      </div>
                    ) : null}

                    <a
                      href={`/?chat=${encodeURIComponent(chat.id)}`}
                      title={chat.title}
                      aria-current={isActive ? "page" : undefined}
                      onClick={(e) => {
                        if (e.button || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
                        e.preventDefault();
                        if (selecting) {
                          toggleSelectId(chat.id);
                          return;
                        }
                        onOpenChat(chat.id);
                      }}
                      className={cn(
                        "flex min-h-9 min-w-0 flex-1 items-center gap-2 rounded-lg px-2.5 py-1.5 text-[0.85rem] no-underline transition-colors",
                        isActive
                          ? "font-semibold text-foreground"
                          : "text-muted-foreground group-hover:text-foreground",
                      )}
                    >
                      {isLive ? (
                        <span
                          className="animate-live-dot size-2 shrink-0 rounded-full bg-primary"
                          aria-hidden="true"
                        />
                      ) : null}
                      <span dir="auto" className="truncate text-start">{chat.title}</span>
                      {isLive ? <span className="sr-only"> (replying)</span> : null}
                    </a>

                    {!selecting ? (
                      <button
                        type="button"
                        disabled={busy}
                        title="Delete chat"
                        aria-label={`Delete chat “${chat.title}”`}
                        onClick={() => onRequestDeleteChats([chat.id], chat.title)}
                        className="mr-1 inline-grid size-7.5 shrink-0 place-items-center rounded-md text-muted-foreground transition-opacity hover:bg-active hover:text-error-text focus-visible:opacity-100 disabled:pointer-events-none disabled:opacity-0 md:opacity-0 md:group-hover:opacity-100 md:group-focus-within:opacity-100"
                      >
                        <Trash2 className="size-3.5" aria-hidden="true" />
                      </button>
                    ) : null}
                  </div>
                );
              })
            )}
          </nav>

          {selecting ? (
            <div className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-1.5 rounded-xl border border-border bg-subtle p-2">
              <span className="text-xs tabular-nums text-muted-foreground" role="status">
                {selectedIds.size ? `${selectedIds.size} selected` : "None selected"}
              </span>
              <button
                type="button"
                onClick={toggleAll}
                className="rounded-md px-2 py-1 text-xs font-semibold text-muted-foreground hover:bg-hover hover:text-foreground"
              >
                {selectedIds.size === chats.length ? "Clear" : "Select all"}
              </button>
              <Button
                variant="destructive"
                size="sm"
                disabled={!selectedIds.size || busy}
                onClick={() => {
                  const ids = Array.from(selectedIds);
                  const singleTitle =
                    ids.length === 1 ? chats.find((c) => c.id === ids[0])?.title : undefined;
                  onRequestDeleteChats(ids, singleTitle);
                }}
                className="col-span-2 w-full"
              >
                Delete
              </Button>
            </div>
          ) : null}
        </div>

        <div className="mt-auto grid gap-1.5 border-t border-border pt-2">
          <div className="grid gap-0.5">
            {profile.sandbox ? (
              <button
                type="button"
                onClick={onOpenSettings}
                className="flex min-h-9 w-full items-center gap-2.5 rounded-lg px-2.5 text-left text-[0.84rem] font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground active:bg-active"
              >
                <Settings className="size-4 shrink-0" aria-hidden="true" />
                <span>Profile settings</span>
              </button>
            ) : null}

            {showConnections ? (
              <button
                type="button"
                onClick={onOpenConnections}
                className="flex min-h-9 w-full items-center gap-2.5 rounded-lg px-2.5 text-left text-[0.84rem] font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground active:bg-active"
              >
                <Link2 className="size-4 shrink-0" aria-hidden="true" />
                <span>Connections</span>
              </button>
            ) : null}

            {showWhitelist ? (
              <button
                type="button"
                onClick={onOpenWhitelist}
                className="flex min-h-9 w-full items-center gap-2.5 rounded-lg px-2.5 text-left text-[0.84rem] font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground active:bg-active"
              >
                <ShieldCheck className="size-4 shrink-0" aria-hidden="true" />
                <span>Whitelist</span>
              </button>
            ) : null}

            <button
              type="button"
              onClick={onOpenAccessibility}
              className="flex min-h-9 w-full items-center gap-2.5 rounded-lg px-2.5 text-left text-[0.84rem] font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground active:bg-active"
            >
              <Accessibility className="size-4 shrink-0" aria-hidden="true" />
              <span>Accessibility</span>
            </button>

            <button
              type="button"
              onClick={onOpenDiagnostics}
              className="flex min-h-9 w-full items-center gap-2.5 rounded-lg px-2.5 text-left text-[0.84rem] font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground active:bg-active"
            >
              <Activity className="size-4 shrink-0" aria-hidden="true" />
              <span>Diagnostics</span>
            </button>

            <button
              type="button"
              onClick={onCycleTheme}
              className="flex min-h-9 w-full items-center gap-2.5 rounded-lg px-2.5 text-left text-[0.84rem] font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground active:bg-active"
            >
              <ThemeIcon className="size-4 shrink-0" aria-hidden="true" />
              <span>{THEME_LABEL[theme]}</span>
            </button>
          </div>

          <div className="flex items-center gap-2.5 border-t border-border px-1 pt-2.5">
            <span
              aria-hidden="true"
              className="grid size-8.5 shrink-0 place-items-center overflow-hidden rounded-lg border border-border-strong bg-elevated text-xs font-semibold text-foreground"
            >
              {profile.avatar && !avatarFailed ? (
                <img
                  src={profile.avatar}
                  alt=""
                  width={34}
                  height={34}
                  onError={() => setAvatarFailed(true)}
                  className="size-full object-cover"
                />
              ) : (
                initial
              )}
            </span>
            <div className="min-w-0 flex-1">
              <strong className="block truncate text-xs font-semibold text-foreground">
                {profile.name}
              </strong>
              <small className="block truncate text-xs text-muted-foreground">
                {roleLabel}
              </small>
            </div>
            {!profile.local ? (
              <Button
                variant="ghost"
                size="sm"
                onClick={onLogout}
                title="Sign out"
                className="px-2"
              >
                <LogOut className="size-3.5 md:hidden" aria-hidden="true" />
                <span>Sign out</span>
              </Button>
            ) : null}
          </div>
        </div>
      </aside>
    </>
  );
}
