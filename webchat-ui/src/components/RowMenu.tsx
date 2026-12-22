import * as React from "react";
import { cn } from "@/lib/utils";

/** A small menu beside a row: its trigger, and what can be done with the row. */
export function RowMenu({ label, icon, className, children }: {
  label: string; icon: React.ReactNode; className?: string; children: (close: () => void) => React.ReactNode;
}) {
  const id = React.useId();
  const trigger = React.useRef<HTMLButtonElement>(null);
  const panel = React.useRef<HTMLDivElement>(null);
  const [open, setOpen] = React.useState(false);
  const close = () => {
    panel.current?.hidePopover();
    trigger.current?.focus({ preventScroll: true });
  };
  React.useLayoutEffect(() => {
    const element = panel.current;
    const button = trigger.current;
    if (!open || !element || !button) return;
    const align = () => {
      const anchor = button.getBoundingClientRect();
      if (anchor.bottom < 0 || anchor.top > innerHeight) {
        element.hidePopover();
        return;
      }
      const height = element.offsetHeight;
      const below = anchor.bottom + 4;
      const top = below + height <= innerHeight - 8 ? below : anchor.top - height - 4;
      element.style.top = Math.max(8, Math.min(top, innerHeight - height - 8)) + "px";
      element.style.left = Math.max(8, Math.min(anchor.right, innerWidth - 8) - element.offsetWidth) + "px";
      element.dataset.placed = "";
    };
    align();
    const observer = new ResizeObserver(align);
    observer.observe(element);
    window.addEventListener("resize", align);
    window.addEventListener("scroll", align, true);
    element.focus({ preventScroll: true });
    return () => {
      delete element.dataset.placed;
      observer.disconnect();
      window.removeEventListener("resize", align);
      window.removeEventListener("scroll", align, true);
    };
  }, [open]);
  return (
    <>
      <button ref={trigger} type="button" popoverTarget={id} aria-label={label} title={label}
        aria-expanded={open} className={cn("people-trigger", className)}>{icon}</button>
      <div ref={panel} id={id} role="group" aria-label={label} tabIndex={-1} popover="auto"
        className="people-actions" onToggle={e => setOpen(e.currentTarget.matches(":popover-open"))}
        onBlur={event => {
          if (event.relatedTarget && event.relatedTarget !== trigger.current &&
            !event.currentTarget.contains(event.relatedTarget)) event.currentTarget.hidePopover();
        }}
        onKeyDown={event => {
          if (event.key === "Escape") {
            event.preventDefault();
            event.stopPropagation();
            close();
          } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            const buttons = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>("button:enabled"));
            const current = buttons.indexOf(document.activeElement as HTMLButtonElement);
            const next = event.key === "ArrowDown" ? current + 1 : (current < 0 ? 0 : current) - 1;
            buttons[(next + buttons.length) % buttons.length]?.focus();
          }
        }}>
        {open && children(close)}
      </div>
    </>
  );
}
