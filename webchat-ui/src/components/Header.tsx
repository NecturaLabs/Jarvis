import * as React from "react";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import {
  ChevronDown,
  AudioLines,
  Brain,
  FolderOpen,
  Globe,
  Gauge,
  ShieldCheck,
  Menu,
  MessageSquare,
  Plus,
  SlidersHorizontal,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { cn } from "@/lib/utils";
import { StatusDetails } from "./StatusDetails";
import type { ActiveView, Profile, ServiceStatus } from "@/types";

interface HeaderProps {
  heading: string;
  status: ServiceStatus | null;
  fileActionsRef: React.Ref<HTMLDivElement>;
  hasConversation: boolean;
  activeView: ActiveView;
  profile: Profile;
  drawerOpen: boolean;
  onToggleDrawer: () => void;
  onChangeView: (view: ActiveView) => void;
  onOpenMobileOptions: () => void;
  onNewChat: () => void;
}

export function Header({
  heading,
  status,
  fileActionsRef,
  hasConversation,
  activeView,
  profile,
  drawerOpen,
  onToggleDrawer,
  onChangeView,
  onOpenMobileOptions,
  onNewChat,
}: HeaderProps) {
  const [showTitle, setShowTitle] = React.useState(false);

  const owner = profile.owner && !profile.local;
  const ownerPage = owner && (activeView === "whitelist" || activeView === "usage");
  const ownerTabs = owner && (
    <>
      <TabsTrigger value="whitelist" title="Whitelist">
        <ShieldCheck aria-hidden="true" />
        <span>Whitelist</span>
      </TabsTrigger>
      <TabsTrigger value="usage" title="Account limits">
        <Gauge aria-hidden="true" />
        <span>Usage</span>
      </TabsTrigger>
    </>
  );
  const showTitleInBar = (activeView === "chat" && hasConversation)
    || (!owner && activeView === "usage") || activeView === "install";
  return (
    <header data-owner={owner || undefined} data-owner-page={ownerPage || undefined} data-title={showTitleInBar || undefined} className="app-header flex min-h-12 items-center justify-between gap-2 border-b border-border bg-surface/95 px-2.5 pt-[max(0.25rem,env(safe-area-inset-top))] pb-1 backdrop-blur-md md:grid md:min-h-13 md:grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)] md:items-center md:gap-2 md:bg-surface md:px-3 md:py-1.5 md:backdrop-blur-none lg:gap-3 lg:px-4">
      {/* Left: menu button (mobile + tablet < lg) + active view/chat title */}
      <div className="flex min-w-0 items-center gap-1.5 sm:gap-2">
        <Button
          variant="ghost"
          size="icon"
          onClick={onToggleDrawer}
          aria-label="Open menu"
          aria-expanded={drawerOpen}
          className="hit-expand lg:hidden"
        >
          <Menu className="size-[19px]" aria-hidden="true" />
        </Button>

        <h1 className={cn(
          "min-w-0 truncate font-display text-base font-semibold leading-tight tracking-[-0.015em] text-foreground",
          ownerPage ? "sr-only" : !showTitleInBar && "md:sr-only",
        )}>
          {activeView === "chat" && hasConversation ? (
            <button type="button" dir="auto" title={heading} onClick={() => setShowTitle(true)}
              aria-haspopup="dialog"
              className="flex min-h-8 max-w-full items-center gap-1 rounded-md text-start">
              <span className="min-w-0 truncate">{heading}</span>
              <ChevronDown aria-hidden="true" className="size-3.5 shrink-0 text-muted-foreground" />
            </button>
          ) : heading}
        </h1>
        <Dialog open={showTitle} onOpenChange={setShowTitle}>
          <DialogContent>
            <DialogTitle>Conversation</DialogTitle>
            <DialogDescription dir="auto" className="text-base text-foreground wrap-anywhere">{heading}</DialogDescription>
          </DialogContent>
        </Dialog>
      </div>

      {/* Center: rock-steady desktop/tablet segmented tabs */}
      <div className="workspace-tabs hidden justify-self-center md:block">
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
            {profile.sandbox ? (
              <TabsTrigger value="sites">
                <Globe className="size-3.5" aria-hidden="true" />
                <span>Sites</span>
              </TabsTrigger>
            ) : null}
            <TabsTrigger value="memory">
              <Brain className="size-3.5" aria-hidden="true" />
              <span>Memory</span>
            </TabsTrigger>
            <TabsTrigger value="voices">
              <AudioLines className="size-3.5" aria-hidden="true" />
              <span>Speech</span>
            </TabsTrigger>
            {ownerTabs}
          </TabsList>
        </Tabs>
      </div>

      <div className="flex min-w-0 shrink-0 items-center justify-end gap-1">
        <div ref={fileActionsRef} className="flex items-center gap-1 empty:hidden" />
        {activeView === "chat" && <StatusDetails status={status} />}
        {/* Mobile-only Chat Options trigger + New Chat */}
        {activeView === "chat" ? (
          <Button
            variant="ghost"
            size="icon"
            onClick={onOpenMobileOptions}
            aria-label="Chat options"
            title="Chat options"
            className="hit-expand md:hidden"
          >
            <SlidersHorizontal className="size-[17px]" aria-hidden="true" />
          </Button>
        ) : null}

        {activeView === "chat" ? (
          <Button
            variant="ghost"
            size="icon"
            onClick={onNewChat}
            aria-label="New chat"
            title="New chat"
            className="hit-expand md:hidden"
          >
            <Plus className="size-[19px]" aria-hidden="true" />
          </Button>
        ) : null}
      </div>
      {owner && (
        <Tabs value={activeView} onValueChange={value => onChangeView(value as ActiveView)}
          className="mobile-owner-tabs md:hidden">
          <TabsList aria-label="Owner tools">{ownerTabs}</TabsList>
        </Tabs>
      )}
    </header>
  );
}
