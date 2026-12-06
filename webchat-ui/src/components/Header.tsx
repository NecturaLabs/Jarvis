import {
  AudioLines,
  Brain,
  Code2,
  FolderOpen,
  Menu,
  MessageSquare,
  Plus,
  SlidersHorizontal,
  Volume2,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { cn } from "@/lib/utils";
import type { ActiveView, Profile } from "@/types";

interface HeaderProps {
  heading: string;
  activeView: ActiveView;
  profile: Profile;
  statusState: "up" | "partial" | "down" | "unknown";
  statusLabel: string;
  statusDetail: string;
  speakReplies: boolean;
  coding: boolean;
  busy: boolean;
  drawerOpen: boolean;
  onToggleDrawer: () => void;
  onChangeView: (view: ActiveView) => void;
  onToggleSpeak: () => void;
  onToggleCoding: () => void;
  onOpenDiagnostics: () => void;
  onOpenMobileOptions: () => void;
  onNewChat: () => void;
}

export function Header({
  heading,
  activeView,
  profile,
  statusState,
  statusLabel,
  statusDetail,
  speakReplies,
  coding,
  busy,
  drawerOpen,
  onToggleDrawer,
  onChangeView,
  onToggleSpeak,
  onToggleCoding,
  onOpenDiagnostics,
  onOpenMobileOptions,
  onNewChat,
}: HeaderProps) {
  const dotClass =
    statusState === "up"
      ? "bg-ok"
      : statusState === "partial"
        ? "bg-warn"
        : statusState === "down"
          ? "bg-error-text"
          : "bg-border-strong";

  const hasActiveMobileMode =
    (Boolean(profile.sandbox) && coding) || (Boolean(profile.speech) && speakReplies);

  const viewTitle =
    activeView === "files"
      ? "Workspace"
      : activeView === "memory"
        ? "Saved memory"
        : activeView === "voices"
          ? "Voices"
          : heading;

  return (
    <>
      <header className="app-header flex min-h-13.5 items-center justify-between gap-2 border-b border-border bg-surface/95 px-2 py-1.5 backdrop-blur-md md:grid md:grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)] md:items-center md:gap-2 md:bg-surface md:px-3 md:backdrop-blur-none lg:gap-3 lg:px-4">
        {/* Left: menu button (mobile + tablet < lg) + active view/chat title */}
        <div className="flex min-w-0 items-center gap-1.5 sm:gap-2">
          <Button
            variant="ghost"
            size="icon-touch"
            onClick={onToggleDrawer}
            aria-label="Open menu"
            aria-expanded={drawerOpen}
            className="lg:hidden md:size-9"
          >
            <Menu className="size-5" aria-hidden="true" />
          </Button>

          <h1
            dir="auto"
            title={viewTitle}
            className="min-w-0 truncate text-start text-[0.95rem] font-semibold tracking-tight text-foreground"
          >
            {viewTitle}
          </h1>
        </div>

        {/* Center: rock-steady desktop/tablet segmented tabs */}
        <div className="hidden justify-self-center md:block">
          <Tabs
            value={activeView}
            onValueChange={(val) => onChangeView(val as ActiveView)}
          >
            <TabsList aria-label="Workspace view">
              <TabsTrigger value="chat">
                <MessageSquare className="size-3.5" aria-hidden="true" />
                <span>Chat</span>
              </TabsTrigger>
              {profile.sandbox ? (
                <TabsTrigger value="files">
                  <FolderOpen className="size-3.5" aria-hidden="true" />
                  <span>Files</span>
                </TabsTrigger>
              ) : null}
              <TabsTrigger value="memory">
                <Brain className="size-3.5" aria-hidden="true" />
                <span>Memory</span>
              </TabsTrigger>
              <TabsTrigger value="voices">
                <AudioLines className="size-3.5" aria-hidden="true" />
                <span>Voices</span>
              </TabsTrigger>
            </TabsList>
          </Tabs>
        </div>

        {/* Right: status + mode toggles (desktop/tablet) or compact native controls (mobile) */}
        <div className="flex shrink-0 items-center justify-end gap-0.5 sm:gap-1 md:gap-1.5">
          <button
            type="button"
            onClick={onOpenDiagnostics}
            title={`${statusDetail} Click for diagnostics.`}
            aria-label={`Service status: ${statusDetail} Open diagnostics`}
            className="inline-flex min-h-11 min-w-11 items-center justify-center gap-1.5 rounded-full border border-transparent px-2 text-xs font-medium text-muted-foreground transition-colors hover:border-border hover:bg-hover hover:text-foreground md:min-h-8 md:min-w-8 xl:px-2.5"
          >
            <span className={`size-2 shrink-0 rounded-full ${dotClass}`} aria-hidden="true" />
            <span className="hidden whitespace-nowrap xl:inline">{statusLabel}</span>
          </button>

          {/* Desktop/tablet Chat mode switches (icon-only below xl so 768px & 1024px stay airy) */}
          {activeView === "chat" && (profile.speech || profile.sandbox) ? (
            <div className="hidden items-center gap-1.5 md:flex">
              <span aria-hidden="true" className="mx-0.5 hidden h-4 w-px bg-border xl:block" />
              {profile.speech ? (
                <button
                  type="button"
                  aria-pressed={speakReplies}
                  aria-label="Speak replies"
                  onClick={onToggleSpeak}
                  title="Automatically speak Jarvis's replies aloud"
                  className={cn(
                    "inline-flex min-h-8 items-center gap-1.5 whitespace-nowrap rounded-lg border px-2 text-xs font-semibold transition-[color,background-color,border-color,transform] duration-150 motion-safe:active:scale-[0.98] xl:px-2.5",
                    speakReplies
                      ? "border-accent-border bg-accent-tint text-foreground hover:bg-hover active:bg-active"
                      : "border-border bg-transparent text-muted-foreground hover:border-border-strong hover:bg-hover hover:text-foreground active:bg-active",
                  )}
                >
                  <Volume2 className="size-3.5 shrink-0" aria-hidden="true" />
                  <span className="hidden xl:inline">Speak replies</span>
                </button>
              ) : null}

              {profile.sandbox ? (
                <button
                  type="button"
                  aria-pressed={coding}
                  aria-label="Coding mode"
                  disabled={busy}
                  onClick={onToggleCoding}
                  title="Enable sandboxed shell and workspace coding tools"
                  className={cn(
                    "inline-flex min-h-8 items-center gap-1.5 whitespace-nowrap rounded-lg border px-2 text-xs font-semibold transition-[color,background-color,border-color,transform] duration-150 motion-safe:active:scale-[0.98] disabled:opacity-50 xl:px-2.5",
                    coding
                      ? "border-accent-border bg-accent-tint text-foreground hover:bg-hover active:bg-active"
                      : "border-border bg-transparent text-muted-foreground hover:border-border-strong hover:bg-hover hover:text-foreground active:bg-active",
                  )}
                >
                  <Code2 className="size-3.5 shrink-0" aria-hidden="true" />
                  <span className="hidden xl:inline">Coding</span>
                </button>
              ) : null}
            </div>
          ) : null}

          {/* Mobile-only Chat Options trigger + New Chat */}
          {activeView === "chat" ? (
            <Button
              variant="ghost"
              size="icon-touch"
              onClick={onOpenMobileOptions}
              aria-label="Chat options"
              title="Chat options"
              className="relative md:hidden"
            >
              <SlidersHorizontal className="size-4.5" aria-hidden="true" />
              {hasActiveMobileMode ? (
                <span
                  aria-hidden="true"
                  className="absolute right-2 top-2 size-2 rounded-full bg-primary"
                />
              ) : null}
            </Button>
          ) : null}

          {activeView === "chat" ? (
            <Button
              variant="ghost"
              size="icon-touch"
              onClick={onNewChat}
              aria-label="New chat"
              title="New chat"
              className="md:hidden"
            >
              <Plus className="size-5" aria-hidden="true" />
            </Button>
          ) : null}
        </div>
      </header>

      {/* Quiet mobile active-mode strip ONLY when Coding or Speak replies is ON (hidden on short landscape) */}
      {activeView === "chat" && hasActiveMobileMode ? (
        <div className="mobile-active-modes flex flex-wrap items-center gap-1.5 border-b border-border bg-subtle px-3 py-1.5 md:hidden">
          {profile.sandbox && coding ? (
            <button
              type="button"
              onClick={onOpenMobileOptions}
              className="inline-flex min-h-9 items-center gap-1.5 rounded-full border border-accent-border bg-accent-tint px-3 text-xs font-semibold text-accent-text"
            >
              <Code2 className="size-3.5" aria-hidden="true" />
              <span>Coding on</span>
            </button>
          ) : null}
          {profile.speech && speakReplies ? (
            <button
              type="button"
              onClick={onOpenMobileOptions}
              className="inline-flex min-h-9 items-center gap-1.5 rounded-full border border-accent-border bg-accent-tint px-3 text-xs font-semibold text-accent-text"
            >
              <Volume2 className="size-3.5" aria-hidden="true" />
              <span>Speak on</span>
            </button>
          ) : null}
        </div>
      ) : null}
    </>
  );
}
