import * as React from "react";
import { Menu, SlidersHorizontal, SquarePen } from "lucide-react";
import { Button } from "@/components/ui/button";

interface HeaderProps {
  heading: string;
  /** Where the page on screen puts its actions. */
  pageActionsRef: React.Ref<HTMLDivElement>;
  /** Stands where the actions will be, before the page is there to bring its own. */
  actions?: React.ReactNode;
  /** The chat needs no heading beside the sidebar, which already marks it. */
  inChat: boolean;
  /** Starts another chat; absent in one that is still empty. */
  onNewChat?: () => void;
  /** The page uses the whole width (a file browser), so its heading does too. */
  wide: boolean;
  drawerOpen: boolean;
  /** The desktop sidebar is put away, so its button is here. */
  sidebarHidden: boolean;
  onToggleDrawer: () => void;
  /** Thinking effort, context and replies, where the message box has no room for them. */
  onOpenOptions: () => void;
}

/**
 * The page's name and its actions. Below the desktop layout it is the one bar at the top of every
 * page, with the button that opens the sidebar; beside the sidebar it is only the page's heading.
 */
export function Header({ heading, pageActionsRef, actions, inChat, wide, drawerOpen, sidebarHidden, onToggleDrawer, onNewChat, onOpenOptions }: HeaderProps) {
  return (
    <header className="app-header" data-chat={inChat || undefined} data-wide={wide || undefined} data-alone={sidebarHidden || undefined}>
      <Button variant="ghost" size="icon" onClick={onToggleDrawer} aria-label="Open menu"
        aria-expanded={drawerOpen} className="app-bar-button">
        <Menu className="size-5" aria-hidden="true" />
      </Button>
      <h1 title={heading} dir="auto">{heading}</h1>
      <div ref={pageActionsRef} className="header-actions">{actions}</div>
      {inChat ? (
        <Button variant="ghost" size="icon" onClick={onOpenOptions} aria-label="Chat options" title="Chat options"
          aria-haspopup="dialog" className="app-bar-button chat-options-button">
          <SlidersHorizontal className="size-5" aria-hidden="true" />
        </Button>
      ) : null}
      {onNewChat ? (
        <Button variant="ghost" size="icon" onClick={onNewChat} aria-label="New chat" title="New chat"
          className="app-bar-button">
          <SquarePen className="size-5" aria-hidden="true" />
        </Button>
      ) : null}
    </header>
  );
}
