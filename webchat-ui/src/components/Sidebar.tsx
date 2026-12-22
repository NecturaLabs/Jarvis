import * as React from "react";
import {
  LogOut,
  Ellipsis,
  PanelLeft,
  Pencil,
  Plus,
  Settings,
  SquareTerminal,
  Trash2,
  ListPlus,
  X,
} from "lucide-react";
import { PageNav } from "@/components/PageNav";
import { RowMenu } from "@/components/RowMenu";
import { AccountMenu, type AccountMenuItem } from "@/components/AccountMenu";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { canRenameChat } from "@/lib/chatTitles";
import { cn } from "@/lib/utils";
import type { ActiveView, ChatListItem, Profile } from "@/types";

interface SidebarProps {
  profile: Profile;
  activeView: ActiveView;
  onChangeView: (view: ActiveView) => void;
  chats: ChatListItem[];
  activeChatId?: string;
  liveChatId?: string;
  busy: boolean;
  drawerOpen: boolean;
  /** On a desktop the sidebar can be put away, and the page takes its width. */
  hidden: boolean;
  onHide: () => void;
  onCloseDrawer: () => void;
  onNewChat: () => void;
  onOpenChat: (id: string) => void;
  onRequestRenameChat: (chat: ChatListItem) => void;
  onRequestDeleteChats: (ids: string[], title?: string) => void;
  installActive?: boolean;
  onOpenInstall?: () => void;
  onOpenSettings: () => void;
  onLogout: () => void;
}

const BUSY_REASON = "Jarvis is replying. Stop the reply or let it finish before you delete a chat.";

export function Sidebar({
  profile,
  activeView,
  onChangeView,
  chats,
  activeChatId,
  liveChatId,
  busy,
  drawerOpen,
  hidden,
  onHide,
  onCloseDrawer,
  onNewChat,
  onOpenChat,
  onRequestRenameChat,
  onRequestDeleteChats,
  installActive,
  onOpenInstall,
  onOpenSettings,
  onLogout,
}: SidebarProps) {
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

  const initial = (Array.from(profile.name || "J")[0] || "J").toUpperCase();
  const roleLabel = profile.owner ? "Owner" : profile.local ? "Local preview" : "Tester";
  const menu: AccountMenuItem[] = [
    { label: "Settings", Icon: Settings, onSelect: onOpenSettings },
    ...(onOpenInstall
      ? [{ label: "CLI & ACP", Icon: SquareTerminal, onSelect: onOpenInstall, current: installActive, desktopOnly: true }]
      : []),
  ];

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
          hidden && "lg:hidden",
        )}
      >
        <div className="flex min-h-10 shrink-0 items-center justify-between gap-2 px-1">
          <a
            href="/"
            onClick={(e) => {
              e.preventDefault();
              onNewChat();
            }}
            className="inline-flex min-h-9 items-center gap-2 pointer-coarse:min-h-11 font-display text-[0.98rem] font-semibold tracking-[-0.02em] text-foreground no-underline"
          >
            <img src="/mark.svg" alt="" width={24} height={24} className="block shrink-0" />
            <span translate="no">Jarvis</span>
          </a>
          <div className="flex items-center gap-1">
            {profile.local ? <Badge variant="accent">Local</Badge> : null}
            <Button variant="ghost" size="icon" onClick={onHide} aria-label="Hide sidebar" title="Hide sidebar"
              className="size-8 text-muted-foreground max-lg:hidden">
              <PanelLeft className="size-4" aria-hidden="true" />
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

        <PageNav profile={profile} activeView={activeView} onChangeView={onChangeView} />

        <div className="sidebar-chats flex min-h-[9rem] flex-1 flex-col gap-1">
          <div className="flex min-h-7 items-center justify-between gap-2 ps-[0.8125rem] pe-1">
            <h2 id="history-label" className="text-xs font-medium text-muted-foreground">
              Recent chats
            </h2>
            {chats.length > 0 ? (
              <button
                type="button"
                aria-pressed={selecting}
                onClick={() => {
                  setSelecting((s) => !s);
                  setSelectedIds(new Set());
                  // On a phone on its side the drawer is one list: bring the chats and their tools into view.
                  if (!selecting) requestAnimationFrame(() => document.getElementById("history-label")?.scrollIntoView({ block: "start" }));
                }}
                className={cn(
                  "hit-expand-sm min-h-7 rounded-md px-2 text-xs font-medium transition-colors hover:bg-hover",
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
              <p className="px-[0.8125rem] py-1 text-xs text-muted-foreground">
                Your chats will appear here.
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
                      <div className="flex pl-2">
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
                          event.currentTarget.parentElement?.querySelector<HTMLButtonElement>(".chat-row-actions")?.click();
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
                        "flex min-h-9.5 min-w-0 flex-1 items-center gap-2 rounded-lg focus-visible:-outline-offset-2 px-[0.8125rem] py-1 text-[0.84rem] no-underline transition-colors lg:min-h-8.5",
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
                      <RowMenu label={`Chat actions for “${chat.title}”`} icon={<Ellipsis aria-hidden="true" />}
                        className={cn("chat-row-actions", isActive && "opacity-100!")}>
                        {(close) => <>
                          {canRenameChat(chat) ? (
                            <button type="button" className="people-action" onClick={() => { close(); onRequestRenameChat(chat); }}>
                              <Pencil aria-hidden="true" />Rename
                            </button>
                          ) : null}
                          <button type="button" className="people-action text-error-text" disabled={busy}
                            onClick={() => { close(); onRequestDeleteChats([chat.id], chat.title); }}>
                            <Trash2 aria-hidden="true" />Delete
                          </button>
                          {busy ? <p className="px-2.5 py-1.5 text-xs text-muted-foreground">{BUSY_REASON}</p> : null}
                        </>}
                      </RowMenu>
                    ) : null}
                  </div>
                );
              })
            )}
          </nav>

          {selecting ? (
            <div className="sidebar-select grid grid-cols-[minmax(0,1fr)_auto] items-center gap-1.5 rounded-xl border border-border bg-subtle p-2">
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
              {busy ? <p className="col-span-2 m-0 text-xs text-muted-foreground">{BUSY_REASON}</p> : null}
            </div>
          ) : null}
        </div>

        <AccountMenu
          name={profile.name}
          role={roleLabel}
          items={menu}
          onSignOut={profile.local ? undefined : onLogout}
          signOutIcon={LogOut}
          avatar={
            <span
              aria-hidden="true"
              className="grid size-7 shrink-0 place-items-center overflow-hidden rounded-lg bg-elevated text-xs font-semibold text-foreground"
            >
              {profile.avatar && !avatarFailed ? (
                <img
                  src={profile.avatar}
                  alt=""
                  width={28}
                  height={28}
                  onError={() => setAvatarFailed(true)}
                  className="size-full object-cover"
                />
              ) : (
                initial
              )}
            </span>
          }
        />
      </aside>
    </>
  );
}
