import { Check, Copy, LoaderCircle, Play, Square } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { cn } from "@/lib/utils";

const control = "grid size-9 place-items-center rounded-lg text-muted-foreground hover:bg-hover hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring [@media(pointer:coarse)]:size-11";

/** Copy `content` to the clipboard and keep a short spoken notice; `what` names it ("Reply", "Message"). */
export function useReplyCopy(content: string, what = "Reply") {
  const [notice, setNotice] = useState("");
  const timer = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(timer.current), []);

  async function copy() {
    try {
      await navigator.clipboard.writeText(content);
      setNotice(`${what} copied.`);
    } catch {
      setNotice(`Could not copy the ${what.toLowerCase()}.`);
    }
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => setNotice(""), 2000);
  }
  return { notice, copied: notice === `${what} copied.`, copy };
}

export function ReplyActions({ label, copied, onCopy, copyLabel = "Copy reply", playing = false, loading = false, onPlay, className }: {
  label: string;
  copied: boolean;
  onCopy: () => void;
  copyLabel?: string;
  playing?: boolean;
  loading?: boolean;
  onPlay?: () => void;
  className?: string;
}) {
  const playLabel = loading ? "Loading reply audio" : playing ? "Stop reply audio" : "Play reply aloud";
  return (
    <div role="group" aria-label={label} className={cn("flex shrink-0 items-center gap-0.5", className)}>
      <button type="button" aria-label={copyLabel} title={copied ? "Copied" : copyLabel} onClick={onCopy} className={control}>
        {copied ? <Check className="size-4 text-ok" aria-hidden="true" /> : <Copy className="size-4" aria-hidden="true" />}
      </button>
      {onPlay ? (
        <button
          type="button"
          aria-label={playLabel}
          title={playLabel}
          aria-disabled={loading || undefined}
          onClick={() => { if (!loading) onPlay(); }}
          className={cn(control, playing && "bg-accent-tint text-accent-text", loading && "cursor-wait")}
        >
          {loading ? <LoaderCircle className="size-4 motion-safe:animate-spin" aria-hidden="true" /> :
            playing ? <Square className="size-3.5 fill-current" aria-hidden="true" /> :
              <Play className="size-4" aria-hidden="true" />}
        </button>
      ) : null}
    </div>
  );
}
