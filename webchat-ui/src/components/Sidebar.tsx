import * as React from "react";
import {
  Accessibility,
  Activity,
  Contrast,
  Gauge,
  Link2,
  LogOut,
  Moon,
  Ellipsis,
  Pencil,
  Plus,
  Settings,
  ShieldCheck,
  SquareTerminal,
  Sun,
  Trash2,
  ListPlus,
  X,
} from "lucide-react";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { canRenameChat } from "@/lib/chatTitles";
import { cn } from "@/lib/utils";
import type { ChatListItem, Profile, ThemeMode } from "@/types";

interface SidebarProps {
  profile: Profile;
  chats: ChatListItem[];
  activeChatId?: string;
  liveChatId?: string;
  busy: boolean;
  drawerOpen: boolean;
  theme: ThemeMode;
  onCloseDrawer: () => void;
  onNewChat: () => void;
  onOpenChat: (id: string) => void;
  onRequestRenameChat: (chat: ChatListItem) => void;
  onRequestDeleteChats: (ids: string[], title?: string) => void;
  whitelistActive?: boolean;
  usageActive: boolean;
  onOpenUsage: () => void;
  installActive?: boolean;
  onOpenInstall?: () => void;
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
  onRequestRenameChat,
  onRequestDeleteChats,
  whitelistActive,
  usageActive,
  onOpenUsage,
  installActive,
  onOpenInstall,
  onOpenSettings,
  onOpenConnections,
  onOpenWhitelist,
  onOpenAccessibility,
  onOpenDiagnostics,
  onCycleTheme,
  onLogout,
}: SidebarProps) {
  const [actions, setActions] = React.useState<ChatListItem | null>(null);
  const [selecting, setSelecting] = React.useState(false);
  const [selectedIds, setSelectedIds] = React.useState<Set<string>>(() => new Set());
  const [avatarFailed, setAvatarFailed] = React.useState(false);
  const drawerRef = React.useRef<HTMLElement | null>(null);
  const closeBtnRef = React.useRef<HTMLButtonElement | null>(null);
  const restoreFocusRef = React.useRef<HTMLElement | null>(null);
  const swipeStartRef = React.useRef<{ x: number; y: number } | null>(null);

  React.useEffect(() => {
    if (!drawerOpen) return;
    restoreFocusRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    closeBtnRef.current?.focus({ preventScroll: true });

    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== "Tab") return;
      const drawer = drawerRef.current;
      if (!drawer || drawer.closest("[inert]")) return;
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

    const mq = window.matchMedia("(min-width: 1024px)");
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
  const showUsage = !profile.local;
  const showWhitelist = Boolean(profile.owner && !profile.local);
  const mobileUtilityOdd =
    ((profile.sandbox ? 1 : 0) + (showConnections ? 1 : 0) + (showWhitelist ? 1 : 0) + (showUsage ? 1 : 0) + 2) % 2 === 1;

  return (
    <>
      {drawerOpen ? (
        <div
          className="fixed inset-0 z-30 bg-[var(--scrim)] lg:hidden"
          onClick={onCloseDrawer}
          aria-hidden="true"
        />
      ) : null}

      <aside
        ref={drawerRef}
        role={drawerOpen ? "dialog" : undefined}
        aria-modal={drawerOpen ? true : undefined}
        aria-label="Navigation and chat history"
        onTouchStart={(e) => {
          if (!drawerOpen || e.touches.length !== 1) return;
          swipeStartRef.current = { x: e.touches[0].clientX, y: e.touches[0].clientY };
        }}
        onTouchEnd={(e) => {
          const start = swipeStartRef.current;
          swipeStartRef.current = null;
          if (!drawerOpen || !start || !e.changedTouches.length) return;
          const dx = e.changedTouches[0].clientX - start.x;
          const dy = e.changedTouches[0].clientY - start.y;
          if (dx < -56 && Math.abs(dx) > Math.abs(dy) * 1.4) {
            onCloseDrawer();
          }
        }}
        className={cn(
          "flex min-h-0 flex-col gap-2 overflow-x-hidden overflow-y-auto bg-background px-3 pt-[max(0.5rem,env(safe-area-inset-top))] pb-[max(0.65rem,env(safe-area-inset-bottom))] lg:gap-2.5 lg:py-3",
          // Mobile & tablet off-canvas drawer (svh avoids jump when mobile Safari address bar resizes)
          "fixed inset-y-0 left-0 z-40 h-svh max-h-dvh w-[min(18.5rem,84dvw)] border-r border-border transition-transform duration-200 ease-out",
          drawerOpen
            ? "translate-x-0 max-lg:shadow-dialog"
            : "-translate-x-full pointer-events-none invisible",
          // Desktop persistent rail (explicitly flat, zero shadow)
          "lg:static lg:z-auto lg:h-auto lg:max-h-none lg:w-auto lg:translate-x-0 lg:border-r-0 lg:shadow-none lg:pointer-events-auto lg:visible",
        )}
      >
        <div className="flex min-h-10 shrink-0 items-center justify-between gap-2 px-1">
          <a
            href="/"
            onClick={(e) => {
              e.preventDefault();
              onNewChat();
            }}
            className="inline-flex min-h-9 items-center gap-2 font-display text-[0.98rem] font-semibold tracking-[-0.02em] text-foreground no-underline"
          >
            <img src="/mark.svg" alt="" width={24} height={24} className="block shrink-0" />
            <span translate="no">Jarvis</span>
          </a>
          <div className="flex items-center gap-1">
            {profile.local ? <Badge variant="accent">Local</Badge> : null}
            <Button
              variant="ghost"
              size="icon"
              onClick={onCycleTheme}
              aria-label={THEME_LABEL[theme]}
              title={THEME_LABEL[theme]}
              className="hit-expand lg:hidden"
            >
              <ThemeIcon className="size-4" aria-hidden="true" />
            </Button>
            <Button
              ref={closeBtnRef}
              variant="ghost"
              size="icon"
              onClick={onCloseDrawer}
              aria-label="Close menu"
              className="hit-expand lg:hidden"
            >
              <X className="size-4" aria-hidden="true" />
            </Button>
          </div>
        </div>

        <button
          type="button"
          onClick={onNewChat}
          className="flex min-h-9.5 w-full shrink-0 items-center gap-2 rounded-xl border border-border bg-surface px-3 text-[0.84rem] font-semibold text-foreground transition-colors hover:border-border-strong hover:bg-hover active:bg-active"
        >
          <Plus className="size-4 text-muted-foreground" aria-hidden="true" />
          <span>New chat</span>
        </button>

        <div className="flex min-h-[9rem] flex-1 flex-col gap-1">
          <div className="flex min-h-7 items-center justify-between gap-2 px-1">
            <h2 id="history-label" className="text-xs font-semibold tracking-[0.01em] text-muted-foreground">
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
                  "hit-expand-sm min-h-7 rounded-md px-2 text-xs font-semibold transition-colors hover:bg-hover",
                  selecting ? "text-accent-text" : "text-muted-foreground hover:text-foreground",
                )}
              >
                {selecting ? "Done" : "Select"}
              </button>
            ) : null}
          </div>

          <nav
            aria-labelledby="history-label"
            className="flex min-h-0 flex-1 flex-col gap-0.5 overflow-x-hidden overflow-y-auto overscroll-contain pr-0.5"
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
                      "group flex min-w-0 items-center gap-0.5 rounded-lg transition-colors",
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
                      aria-keyshortcuts={selecting ? undefined : "Shift+F10"}
                      onKeyDown={(event) => {
                        if (!selecting && (event.key === "ContextMenu" || (event.shiftKey && event.key === "F10"))) {
                          event.preventDefault();
                          setActions(chat);
                        }
                      }}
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
                        "flex min-h-9.5 min-w-0 flex-1 items-center gap-2 rounded-lg px-2.5 py-1 text-[0.84rem] no-underline transition-colors lg:min-h-8.5",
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
                      {chat.waiting ? (
                        <span className="ms-auto inline-flex shrink-0 items-center gap-1 text-xs tabular-nums text-muted-foreground">
                          <ListPlus className="size-3" aria-hidden="true" />
                          <span aria-hidden="true">{chat.waiting}</span>
                          <span className="sr-only"> ({chat.waiting} waiting)</span>
                        </span>
                      ) : null}
                    </a>

                    {!selecting ? (
                      <button
                        type="button"
                        title="Chat actions (Shift+F10)"
                        aria-label={`Chat actions for “${chat.title}”`}
                        aria-haspopup="dialog"
                        tabIndex={isActive ? 0 : -1}
                        onClick={() => setActions(chat)}
                        className="inline-grid size-9 shrink-0 place-items-center rounded-md text-muted-foreground hover:bg-active hover:text-foreground lg:size-8"
                      >
                        <Ellipsis className="size-4" aria-hidden="true" />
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
                className="hit-expand-sm rounded-md px-2 py-1 text-xs font-semibold text-muted-foreground hover:bg-hover hover:text-foreground"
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
                className="col-span-2 min-h-9 w-full"
              >
                Delete
              </Button>
            </div>
          ) : null}
        </div>

        <div className="mt-auto grid shrink-0 gap-1.5 border-t border-border pt-2">
          <div className="grid grid-cols-2 gap-1 lg:grid-cols-1 lg:gap-0.5">
            {profile.sandbox ? (
              <button
                type="button"
                onClick={onOpenSettings}
                className="flex min-h-9 w-full items-center gap-2 rounded-lg border border-border/60 bg-surface/50 px-2.5 text-left text-[0.78rem] font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground active:bg-active lg:min-h-8.5 lg:gap-2.5 lg:border-transparent lg:bg-transparent lg:text-[0.83rem]"
              >
                <Settings className="size-3.5 shrink-0 lg:size-4" aria-hidden="true" />
                <span className="truncate lg:hidden">Profile</span>
                <span className="hidden truncate lg:inline">Profile settings</span>
              </button>
            ) : null}

            {showConnections ? (
              <button
                type="button"
                onClick={onOpenConnections}
                className="flex min-h-9 w-full items-center gap-2 rounded-lg border border-border/60 bg-surface/50 px-2.5 text-left text-[0.78rem] font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground active:bg-active lg:min-h-8.5 lg:gap-2.5 lg:border-transparent lg:bg-transparent lg:text-[0.83rem]"
              >
                <Link2 className="size-3.5 shrink-0 lg:size-4" aria-hidden="true" />
                <span className="truncate">Connections</span>
              </button>
            ) : null}

            {showUsage ? (
              <button
                type="button"
                aria-current={usageActive ? "page" : undefined}
                onClick={onOpenUsage}
                className={cn(
                  "flex min-h-9 w-full items-center gap-2 rounded-lg border border-border/60 px-2.5 text-left text-[0.78rem] font-medium transition-colors hover:bg-hover hover:text-foreground active:bg-active lg:min-h-8.5 lg:gap-2.5 lg:border-transparent lg:text-[0.83rem]",
                  usageActive ? "bg-active text-foreground" : "bg-surface/50 text-muted-foreground lg:bg-transparent",
                )}
              >
                <Gauge className="size-3.5 shrink-0 lg:size-4" aria-hidden="true" />
                <span className="truncate">Usage</span>
              </button>
            ) : null}

            {onOpenInstall ? (
              <button
                type="button"
                aria-current={installActive ? "page" : undefined}
                onClick={onOpenInstall}
                className={cn(
                  "hidden min-h-8.5 w-full items-center gap-2.5 rounded-lg border border-transparent px-2.5 text-left text-[0.83rem] font-medium transition-colors hover:bg-hover hover:text-foreground active:bg-active lg:flex",
                  installActive ? "bg-active text-foreground" : "text-muted-foreground",
                )}
              >
                <SquareTerminal className="size-4 shrink-0" aria-hidden="true" />
                CLI &amp; ACP
              </button>
            ) : null}

            {showWhitelist ? (
              <button
                type="button"
                aria-current={whitelistActive ? "page" : undefined}
                onClick={onOpenWhitelist}
                className={cn(
                  "flex min-h-9 w-full items-center gap-2 rounded-lg border border-border/60 px-2.5 text-left text-[0.78rem] font-medium transition-colors hover:bg-hover hover:text-foreground active:bg-active lg:min-h-8.5 lg:gap-2.5 lg:border-transparent lg:text-[0.83rem]",
                  whitelistActive ? "bg-active text-foreground" : "bg-surface/50 text-muted-foreground lg:bg-transparent",
                )}
              >
                <ShieldCheck className="size-3.5 shrink-0 lg:size-4" aria-hidden="true" />
                <span className="truncate">Whitelist</span>
              </button>
            ) : null}

            <button
              type="button"
              onClick={onOpenAccessibility}
              className="flex min-h-9 w-full items-center gap-2 rounded-lg border border-border/60 bg-surface/50 px-2.5 text-left text-[0.78rem] font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground active:bg-active lg:min-h-8.5 lg:gap-2.5 lg:border-transparent lg:bg-transparent lg:text-[0.83rem]"
            >
              <Accessibility className="size-3.5 shrink-0 lg:size-4" aria-hidden="true" />
              <span className="wrap-anywhere">Accessibility</span>
            </button>

            <button
              type="button"
              onClick={onOpenDiagnostics}
              className={cn(
                "flex min-h-9 w-full items-center gap-2 rounded-lg border border-border/60 bg-surface/50 px-2.5 text-left text-[0.78rem] font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground active:bg-active lg:min-h-8.5 lg:gap-2.5 lg:border-transparent lg:bg-transparent lg:text-[0.83rem]",
                mobileUtilityOdd && "col-span-2 lg:col-span-1",
              )}
            >
              <Activity className="size-3.5 shrink-0 lg:size-4" aria-hidden="true" />
              <span className="truncate">Diagnostics</span>
            </button>

            <button
              type="button"
              onClick={onCycleTheme}
              className="hidden min-h-8.5 w-full items-center gap-2.5 rounded-lg px-2.5 text-left text-[0.83rem] font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground active:bg-active lg:flex"
            >
              <ThemeIcon className="size-4 shrink-0" aria-hidden="true" />
              <span>{THEME_LABEL[theme]}</span>
            </button>
          </div>

          <div className="flex items-center gap-2 border-t border-border px-1 pt-2">
            <span
              aria-hidden="true"
              className="grid size-8 shrink-0 place-items-center overflow-hidden rounded-lg border border-border-strong bg-elevated text-xs font-semibold text-foreground"
            >
              {profile.avatar && !avatarFailed ? (
                <img
                  src={profile.avatar}
                  alt=""
                  width={32}
                  height={32}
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
              <small className="block truncate text-[11px] text-muted-foreground">
                {roleLabel}
              </small>
            </div>
            {!profile.local ? (
              <Button
                variant="ghost"
                size="sm"
                onClick={onLogout}
                title="Sign out"
                className="hit-expand min-h-8 px-2"
              >
                <LogOut className="size-3.5 lg:hidden" aria-hidden="true" />
                <span>Sign out</span>
              </Button>
            ) : null}
          </div>
        </div>
      </aside>
      <Dialog open={Boolean(actions)} onOpenChange={(open) => { if (!open) setActions(null); }}>
        {actions ? (
          <DialogContent>
            <DialogTitle>Chat actions</DialogTitle>
            <DialogDescription dir="auto" className="wrap-anywhere">{actions.title}</DialogDescription>
            {canRenameChat(actions) ? (
              <Button variant="outline" onClick={() => {
                setActions(null);
                onRequestRenameChat(actions);
              }}>
                <Pencil aria-hidden="true" /> Rename chat
              </Button>
            ) : null}
            <Button variant="destructive-outline" disabled={busy} onClick={() => {
              setActions(null);
              onRequestDeleteChats([actions.id], actions.title);
            }}>
              <Trash2 aria-hidden="true" /> Delete chat
            </Button>
          </DialogContent>
        ) : null}
      </Dialog>
    </>
  );
}
