import { Square } from "lucide-react";
import { Button } from "@/components/ui/button";
import { elapsedWords } from "@/lib/runWords";
import { useNow } from "@/lib/useNow";

/**
 * Said before anything is sent from a chat while Jarvis works in another one of the profile: where
 * it works and for how long, a way to go there, and Stop. What is typed here waits in the queue.
 */
export function OtherRunNotice({ chat, title, startedAt, onOpen, onStop }: {
  chat: string;
  title: string;
  /** When the run began (ms). */
  startedAt: number;
  onOpen: () => void;
  onStop: () => void;
}) {
  const now = useNow(startedAt);
  const worked = Math.max(0, (now - startedAt) / 1000);
  const label = title.trim() || "another chat";
  return (
    <div
      role="status"
      className="mb-2 flex flex-wrap items-center gap-x-3 gap-y-1.5 rounded-xl fill border border-transparent bg-subtle px-3 py-2 text-xs"
    >
      <p className="m-0 min-w-0 flex-1 basis-48 text-foreground">
        Jarvis is working in{" "}
        <a
          href={`/?chat=${encodeURIComponent(chat)}`}
          onClick={(event) => {
            event.preventDefault();
            onOpen();
          }}
          title={label}
          dir="auto"
          className="inline-block max-w-full truncate align-bottom font-semibold text-accent-text underline underline-offset-2 sm:max-w-[22rem]"
        >
          {label}
        </a>
        {/* The time ticks: kept out of the status, so a screen reader hears the line once. */}
        <span aria-hidden="true" className="ms-1.5 whitespace-nowrap tabular-nums text-muted-foreground">{elapsedWords(worked)}</span>
      </p>
      <Button variant="secondary" size="xs" onClick={onStop} className="queue-action shrink-0">
        <Square className="size-3" aria-hidden="true" />
        <span>Stop</span>
      </Button>
    </div>
  );
}
