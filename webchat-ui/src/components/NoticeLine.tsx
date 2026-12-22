import * as React from "react";
import { Info, Undo2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import type { Notice } from "@/types";

/**
 * The line above the composer where the page says what its last action did: that a stop started the
 * next message, that a message is back in the box, that one was removed (with Undo). It is always on
 * the page, so a screen reader hears the words when they appear; it stays while the pointer or focus
 * is on its button, and an error takes its place.
 */
export function NoticeLine({ notice, hidden, onHold }: {
  notice: Notice | null;
  /** An error is shown instead. */
  hidden?: boolean;
  /** The pointer or focus is on the line (true), or left it. */
  onHold?: (held: boolean) => void;
}) {
  const shown = Boolean(notice?.text) && !hidden;
  // A line that goes (an error took its place) is no longer held by a pointer that cannot leave it.
  React.useEffect(() => (shown ? () => onHold?.(false) : undefined), [shown, onHold]);
  // One element for good, so a screen reader that watches it hears words put into it.
  return (
    <div
      role="status"
      onPointerEnter={shown ? () => onHold?.(true) : undefined}
      onPointerLeave={shown ? () => onHold?.(false) : undefined}
      onFocus={shown ? () => onHold?.(true) : undefined}
      onBlur={shown ? () => onHold?.(false) : undefined}
      className={
        shown
          ? "notice-line mb-2 flex min-h-9 flex-wrap items-center gap-x-2 gap-y-1 rounded-xl fill border border-transparent bg-subtle py-1.5 pe-2 ps-3 text-xs text-foreground"
          : "sr-only"
      }
    >
      {shown && notice ? (
        <>
          <Info className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
          <p className="m-0 min-w-0 flex-1 basis-40 break-words">{notice.text}</p>
          {notice.undo ? (
            <Button variant="secondary" size="xs" onClick={notice.undo} className="queue-action shrink-0">
              <Undo2 className="size-3" aria-hidden="true" />
              <span>Undo</span>
            </Button>
          ) : null}
        </>
      ) : null}
    </div>
  );
}
