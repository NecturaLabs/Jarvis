import * as React from "react";
import { RotateCw, X } from "lucide-react";
import { Button } from "@/components/ui/button";

export const UPDATE_TEXT = "A new version is ready.";

interface UpdateNoticeProps {
  shown: boolean;
  editing?: boolean;
  onReload: () => void;
  onDismiss: () => void;
}

/**
 * Says a newer page has been published. It floats under the header rather than pushing the page
 * down under the pointer, and its words reach screen readers through a live region that is always
 * on the page (one added together with its words may not be announced).
 */
export function UpdateNotice({ shown, editing, onReload, onDismiss }: UpdateNoticeProps) {
  const cardRef = React.useRef<HTMLDivElement | null>(null);
  /** Where the focus came from, to go back to when the notice is dismissed from the keyboard. */
  const cameFromRef = React.useRef<HTMLElement | null>(null);

  const dismiss = () => {
    const hadFocus = cardRef.current?.contains(document.activeElement) ?? false;
    const back = cameFromRef.current;
    onDismiss();
    if (!hadFocus) return;
    if (back?.isConnected) back.focus({ preventScroll: true });
    else document.getElementById("main")?.focus({ preventScroll: true });
  };

  return (
    <>
      {/* Only the words and that there is an action, not the buttons' names. */}
      <div role="status" className="sr-only">
        {shown ? `${UPDATE_TEXT} Actions available.` : ""}
      </div>
      {shown ? (
        <div className="relative z-20 h-0">
          <div className="pointer-events-none absolute inset-x-0 top-2 flex justify-center px-3 sm:px-4">
            <div
              ref={cardRef}
              onFocus={(e) => {
                const from = e.relatedTarget;
                if (from instanceof HTMLElement && !e.currentTarget.contains(from)) cameFromRef.current = from;
              }}
              className="update-notice animate-notice-enter pointer-events-auto flex min-w-0 max-w-full items-center gap-2 rounded-xl border border-border-strong bg-elevated py-1.5 pe-1.5 ps-3 text-sm text-foreground shadow-float"
            >
              {/* The narrowest phones keep the words on one line without it. */}
              <RotateCw className="size-4 shrink-0 text-muted-foreground max-[22.5rem]:hidden" aria-hidden="true" />
              <p className="m-0 min-w-0 pe-1">{editing ? "Finish editing before reloading." : UPDATE_TEXT}</p>
              <Button size="sm" onClick={onReload}>
                {editing ? "Review" : "Reload"}
              </Button>
              <Button
                variant="ghost"
                size="sm"
                className="size-8 shrink-0 px-0"
                aria-label="Dismiss update notice"
                onClick={dismiss}
              >
                <X className="size-4" aria-hidden="true" />
              </Button>
            </div>
          </div>
        </div>
      ) : null}
    </>
  );
}
