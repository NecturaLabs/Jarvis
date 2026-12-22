import * as React from "react";
import { createPortal } from "react-dom";
import { X } from "lucide-react";
import { useCloseRequest } from "@/lib/closeRequest";
import { cn } from "@/lib/utils";

/* --- CSP-safe Modal Dialog (zero runtime <style> injection, full WAI-ARIA + focus trap) --- */

interface DialogContextValue {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  titleId: string;
  descriptionId: string;
}

const DialogContext = React.createContext<DialogContextValue | null>(null);

function useDialogContext() {
  const ctx = React.useContext(DialogContext);
  if (!ctx) throw new Error("Dialog subcomponents must be rendered inside <Dialog>.");
  return ctx;
}

const FOCUSABLE_SELECTOR = [
  "a[href]",
  "button:not([disabled])",
  "input:not([disabled]):not([type='hidden'])",
  "select:not([disabled])",
  "textarea:not([disabled])",
  "[tabindex]:not([tabindex='-1'])",
].join(", ");

let openDialogCount = 0;
/** The open windows, the front one last: Escape closes only that one. */
const openPanels: object[] = [];

function lockBackground(lock: boolean) {
  const rootEl = document.getElementById("root");
  if (lock) {
    openDialogCount += 1;
    if (openDialogCount === 1) {
      document.body.classList.add("dialog-scroll-locked");
      if (rootEl) rootEl.setAttribute("inert", "");
    }
  } else {
    openDialogCount = Math.max(0, openDialogCount - 1);
    if (openDialogCount === 0) {
      document.body.classList.remove("dialog-scroll-locked");
      if (rootEl) rootEl.removeAttribute("inert");
    }
  }
}

export function Dialog({
  open = false,
  onOpenChange,
  children,
}: {
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  children: React.ReactNode;
}) {
  const baseId = React.useId();
  // Callers pass a new function on every render. Held here, it never re-runs the open effect,
  // which would take the focus back from the button the user is on.
  const latestChange = React.useRef(onOpenChange);
  React.useLayoutEffect(() => {
    latestChange.current = onOpenChange;
  });
  const handleChange = React.useCallback((next: boolean) => latestChange.current?.(next), []);
  const value = React.useMemo<DialogContextValue>(
    () => ({
      open,
      onOpenChange: handleChange,
      titleId: `${baseId}-title`,
      descriptionId: `${baseId}-desc`,
    }),
    [open, handleChange, baseId],
  );
  return <DialogContext.Provider value={value}>{children}</DialogContext.Provider>;
}

export function DialogTrigger({
  children,
  ...props
}: React.ButtonHTMLAttributes<HTMLButtonElement>) {
  const { onOpenChange } = useDialogContext();
  return (
    <button type="button" onClick={() => onOpenChange(true)} {...props}>
      {children}
    </button>
  );
}

export function DialogPortal({ children }: { children: React.ReactNode }) {
  const { open } = useDialogContext();
  if (!open || typeof document === "undefined") return null;
  return createPortal(children, document.body);
}

export const DialogClose = React.forwardRef<
  HTMLButtonElement,
  React.ButtonHTMLAttributes<HTMLButtonElement>
>(({ onClick, ...props }, ref) => {
  const { onOpenChange } = useDialogContext();
  return (
    <button
      ref={ref}
      type="button"
      onClick={(e) => {
        onClick?.(e);
        if (!e.defaultPrevented) onOpenChange(false);
      }}
      {...props}
    />
  );
});
DialogClose.displayName = "DialogClose";

export const DialogOverlay = React.forwardRef<
  HTMLDivElement,
  React.HTMLAttributes<HTMLDivElement>
>(({ className, onClick, ...props }, ref) => {
  const { onOpenChange } = useDialogContext();
  return (
    <div
      ref={ref}
      data-state="open"
      aria-hidden="true"
      onClick={(e) => {
        onClick?.(e);
        if (!e.defaultPrevented) onOpenChange(false);
      }}
      className={cn(
        "dialog-overlay fixed inset-0 z-50 bg-[var(--scrim)] backdrop-blur-[4px]",
        className,
      )}
      {...props}
    />
  );
});
DialogOverlay.displayName = "DialogOverlay";

export interface DialogContentProps extends React.HTMLAttributes<HTMLDivElement> {
  showClose?: boolean;
  showHandle?: boolean;
  closeLabel?: string;
  /** Keep initial focus on the dialog container rather than slapping a focus ring on a button when opened.
      An element marked `data-initial-focus` (Cancel, in a destructive confirmation) comes first. */
  focusContainerOnOpen?: boolean;
}

export const DialogContent = React.forwardRef<HTMLDivElement, DialogContentProps>(
  (
    {
      className,
      children,
      showClose = true,
      showHandle = true,
      closeLabel = "Close dialog",
      focusContainerOnOpen = true,
      onKeyDown,
      ...props
    },
    ref,
  ) => {
    const { open, onOpenChange, titleId, descriptionId } = useDialogContext();
    const innerRef = React.useRef<HTMLDivElement | null>(null);
    const restoreFocusRef = React.useRef<HTMLElement | null>(null);
    useCloseRequest(open, () => onOpenChange(false));

    const setRefs = React.useCallback(
      (node: HTMLDivElement | null) => {
        innerRef.current = node;
        if (typeof ref === "function") ref(node);
        else if (ref) ref.current = node;
      },
      [ref],
    );

    React.useEffect(() => {
      if (!open) return;
      restoreFocusRef.current =
        document.activeElement instanceof HTMLElement ? document.activeElement : null;
      lockBackground(true);

      const panel = innerRef.current;
      if (panel) {
        const chosen = panel.querySelector<HTMLElement>("[data-initial-focus]");
        if (chosen || focusContainerOnOpen) {
          (chosen ?? panel).focus({ preventScroll: true });
        } else {
          const first = panel.querySelector<HTMLElement>(FOCUSABLE_SELECTOR);
          (first || panel).focus({ preventScroll: true });
        }
      }

      openPanels.push(restoreFocusRef);
      const onWindowKey = (e: KeyboardEvent) => {
        if (e.key !== "Escape" || e.defaultPrevented || openPanels.at(-1) !== restoreFocusRef) return;
        // The default action is the same request to close, made a second time.
        e.preventDefault();
        e.stopPropagation();
        onOpenChange(false);
      };
      window.addEventListener("keydown", onWindowKey);

      return () => {
        window.removeEventListener("keydown", onWindowKey);
        openPanels.splice(openPanels.indexOf(restoreFocusRef), 1);
        lockBackground(false);
        const prev = restoreFocusRef.current;
        if (prev && document.contains(prev)) {
          prev.focus({ preventScroll: true });
        }
        // What the window did can take away the button that opened it, as a deleted row does.
        requestAnimationFrame(() => {
          if (document.activeElement === document.body) document.getElementById("main")?.focus({ preventScroll: true });
        });
      };
    }, [open, focusContainerOnOpen, onOpenChange]);

    const handlePanelKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
      onKeyDown?.(e);
      if (e.defaultPrevented || e.key !== "Tab") return;
      const panel = innerRef.current;
      if (!panel) return;
      const focusables = Array.from(panel.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)).filter(
        (el) => el.offsetParent !== null,
      );
      if (!focusables.length) {
        e.preventDefault();
        panel.focus();
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = document.activeElement;
      if (e.shiftKey) {
        if (active === first || active === panel || !panel.contains(active)) {
          e.preventDefault();
          last.focus();
        }
      } else if (active === last || !panel.contains(active)) {
        e.preventDefault();
        first.focus();
      }
    };

    return (
      <DialogPortal>
        <DialogOverlay />
        <div
          ref={setRefs}
          role="dialog"
          aria-modal="true"
          aria-labelledby={titleId}
          aria-describedby={descriptionId}
          data-state="open"
          tabIndex={-1}
          onKeyDown={handlePanelKeyDown}
          className={cn(
            "dialog-panel fixed z-50 flex w-full flex-col overflow-hidden border border-border bg-surface text-foreground shadow-dialog focus:outline-none",
            // Mobile: bottom sheet
            "inset-x-0 bottom-0 max-h-[90dvh] rounded-t-2xl border-x-0 border-b-0 px-4 pt-3 pb-[max(1.25rem,env(safe-area-inset-bottom))]",
            // Desktop: centered modal
            "sm:inset-auto sm:left-1/2 sm:top-1/2 sm:max-h-[calc(100dvh-2.5rem)] sm:w-[min(32rem,calc(100%-2rem))] sm:-translate-x-1/2 sm:-translate-y-1/2 sm:rounded-2xl sm:border sm:p-6",
            className,
          )}
          {...props}
        >
          {showHandle ? (
            <span
              aria-hidden="true"
              className="mx-auto mb-2.5 block h-1 w-9 shrink-0 rounded-full bg-border-strong/75 sm:hidden"
            />
          ) : null}
          {children}
          {showClose ? (
            <DialogClose
              aria-label={closeLabel}
              className="hit-expand absolute right-3 top-3 inline-grid size-9 place-items-center rounded-lg text-muted-foreground transition-colors pointer-coarse:size-11 hover:bg-hover hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring sm:right-4 sm:top-4"
            >
              <X className="size-4" aria-hidden="true" />
            </DialogClose>
          ) : null}
        </div>
      </DialogPortal>
    );
  },
);
DialogContent.displayName = "DialogContent";

export function DialogHeader({ className, ...props }: React.HTMLAttributes<HTMLDivElement>) {
  return <div className={cn("mb-3 flex shrink-0 flex-col gap-0.5 pr-10 sm:mb-3.5 sm:gap-1 sm:pr-11", className)} {...props} />;
}

export const DialogTitle = React.forwardRef<
  HTMLHeadingElement,
  React.HTMLAttributes<HTMLHeadingElement>
>(({ className, ...props }, ref) => {
  const { titleId } = useDialogContext();
  return (
    <h2
      ref={ref}
      id={titleId}
      className={cn("font-display text-[1.0625rem] font-semibold tracking-[-0.02em] text-foreground sm:text-lg", className)}
      {...props}
    />
  );
});
DialogTitle.displayName = "DialogTitle";

export const DialogDescription = React.forwardRef<
  HTMLParagraphElement,
  React.HTMLAttributes<HTMLParagraphElement>
>(({ className, ...props }, ref) => {
  const { descriptionId } = useDialogContext();
  return (
    <p
      ref={ref}
      id={descriptionId}
      className={cn("text-[0.8125rem] leading-relaxed text-muted-foreground sm:text-sm", className)}
      {...props}
    />
  );
});
DialogDescription.displayName = "DialogDescription";
