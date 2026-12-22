import * as React from "react";
import { Settings } from "lucide-react";

export interface AccountMenuItem {
  label: string;
  Icon: React.ComponentType<{ "aria-hidden"?: "true" }>;
  onSelect: () => void;
  /** This item's page is the one on screen. */
  current?: boolean;
  /** The menu stays open, for a setting that changes in place. */
  stays?: boolean;
  /** Hidden below the desktop layout. */
  desktopOnly?: boolean;
}

/** Who is signed in, and under it everything about the account and the app: one quiet row, so the
    chats keep the sidebar. */
export function AccountMenu({ name, role, avatar, items, onSignOut, signOutIcon: SignOut }: {
  name: string | null;
  role: string;
  avatar: React.ReactNode;
  items: AccountMenuItem[];
  onSignOut?: () => void;
  signOutIcon: AccountMenuItem["Icon"];
}) {
  const id = React.useId();
  const trigger = React.useRef<HTMLButtonElement>(null);
  const panel = React.useRef<HTMLDivElement>(null);
  const [open, setOpen] = React.useState(false);

  React.useLayoutEffect(() => {
    if (!open) return;
    const place = () => {
      const box = trigger.current?.getBoundingClientRect();
      const style = panel.current?.style;
      if (!box || !style) return;
      style.left = `${box.left}px`;
      style.width = `${box.width}px`;
      style.bottom = `${innerHeight - box.top + 6}px`;
      style.maxHeight = `${Math.max(80, box.top - 14)}px`;
    };
    place();
    window.addEventListener("resize", place);
    return () => window.removeEventListener("resize", place);
  }, [open]);

  // Closing first returns the focus to the trigger, where a dialog opened next gives it back.
  const choose = (run: () => void) => {
    panel.current?.hidePopover();
    trigger.current?.focus({ preventScroll: true });
    run();
  };

  return (
    <div className="shrink-0 border-t border-border pt-2" onKeyDown={(event) => {
      if (event.key !== "Escape" || !open) return;
      event.preventDefault();
      event.stopPropagation();
      panel.current?.hidePopover();
      trigger.current?.focus({ preventScroll: true });
    }}>
      <button ref={trigger} type="button" popoverTarget={id} aria-controls={id} aria-expanded={open}
        aria-label={`Settings and account, ${name ?? "Jarvis"}, ${role}`}
        className="flex min-h-11 w-full items-center gap-2.5 rounded-lg px-2 text-start transition-colors hover:bg-hover aria-expanded:bg-hover">
        {avatar}
        <span className="grid min-w-0 flex-1">
          <span dir="auto" className="truncate text-left text-[0.8125rem] font-medium text-foreground">{name}</span>
          <span className="truncate text-xs text-muted-foreground">{role}</span>
        </span>
        <Settings className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
      </button>
      <div ref={panel} id={id} popover="auto" role="group" aria-label="Settings and account"
        className="account-menu" onToggle={(event) => setOpen(event.newState === "open")}>
        {items.map(({ label, Icon, onSelect, current, stays, desktopOnly }, index) => (
          // By place: a setting that changes its words in place keeps the focus.
          <button key={index} type="button" aria-current={current ? "page" : undefined}
            onClick={() => (stays ? onSelect() : choose(onSelect))} className={desktopOnly ? "max-lg:hidden" : undefined}>
            <Icon aria-hidden="true" />{label}
          </button>
        ))}
        {onSignOut ? (
          <>
            <hr />
            <button type="button" onClick={() => choose(onSignOut)}><SignOut aria-hidden="true" />Sign out</button>
          </>
        ) : null}
      </div>
    </div>
  );
}
