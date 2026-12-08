import { CornerDownRight, PencilLine, X } from "lucide-react";
import { cn } from "@/lib/utils";
import type { QueuedMessage } from "@/types";

interface FollowUpQueueProps {
  queue: QueuedMessage[];
  pendingSteers: string[];
  busy: boolean;
  onSend: (id: string) => void;
  onEdit: (id: string) => void;
  onRemove: (id: string) => void;
}

/**
 * What waits on the running reply: steers Jarvis reads at its next step, then messages queued to
 * send in order once it finishes, each still changeable.
 */
export function FollowUpQueue({ queue, pendingSteers, busy, onSend, onEdit, onRemove }: FollowUpQueueProps) {
  if (!queue.length && !pendingSteers.length) return null;
  return (
    <section
      aria-label="Waiting messages"
      className="mb-2 overflow-hidden rounded-xl border border-border bg-subtle text-xs"
    >
      {pendingSteers.length ? (
        <>
          <h2 className="m-0 px-3 pb-1 pt-2 text-xs font-semibold text-muted-foreground">
            Joins this reply at its next step
          </h2>
          <ul className="m-0 list-none p-0">
            {pendingSteers.map((text, i) => (
              <li
                key={`${i}-${text}`}
                className="flex min-h-8 items-center gap-1.5 border-t border-border px-3 py-1 first:border-t-0"
              >
                <CornerDownRight className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                <span dir="auto" className="min-w-0 flex-1 truncate text-start text-foreground">
                  {text}
                </span>
              </li>
            ))}
          </ul>
        </>
      ) : null}
      {queue.length ? (
        <>
          <h2
            className={cn(
              "m-0 px-3 pb-1 pt-2 text-xs font-semibold text-muted-foreground",
              pendingSteers.length > 0 && "border-t border-border",
            )}
          >
            {busy ? "Sends after this reply" : "Queued"}
            <span className="ms-1.5 font-normal tabular-nums">{queue.length}</span>
          </h2>
          <ol className="m-0 list-none p-0">
            {queue.map((item, i) => (
              <li
                key={item.id}
                className="flex items-center gap-1.5 border-t border-border py-1 pe-1.5 ps-3 first:border-t-0"
              >
                <span aria-hidden="true" className="w-3.5 shrink-0 tabular-nums text-muted-foreground">
                  {i + 1}
                </span>
                <span dir="auto" className="min-w-0 flex-1 truncate text-start text-foreground">
                  {item.text}
                </span>
                <button
                  type="button"
                  onClick={() => onSend(item.id)}
                  aria-label={busy ? `Steer now: ${item.text}` : `Send now: ${item.text}`}
                  className="hit-expand-sm inline-flex min-h-7 shrink-0 items-center gap-1 rounded-md px-2 font-semibold text-accent-text transition-colors hover:bg-hover"
                >
                  <CornerDownRight className="size-3.5" aria-hidden="true" />
                  <span>{busy ? "Steer now" : "Send now"}</span>
                </button>
                <button
                  type="button"
                  onClick={() => onEdit(item.id)}
                  aria-label={`Edit queued message: ${item.text}`}
                  title="Edit"
                  className="hit-expand inline-grid size-7 shrink-0 place-items-center rounded-md text-muted-foreground transition-colors hover:bg-hover hover:text-foreground"
                >
                  <PencilLine className="size-3.5" aria-hidden="true" />
                </button>
                <button
                  type="button"
                  onClick={() => onRemove(item.id)}
                  aria-label={`Remove queued message: ${item.text}`}
                  title="Remove"
                  className="hit-expand inline-grid size-7 shrink-0 place-items-center rounded-md text-muted-foreground transition-colors hover:bg-hover hover:text-foreground"
                >
                  <X className="size-3.5" aria-hidden="true" />
                </button>
              </li>
            ))}
          </ol>
        </>
      ) : null}
    </section>
  );
}
