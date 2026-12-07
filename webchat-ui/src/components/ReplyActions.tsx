import { Check, Copy, LoaderCircle, Play, Square } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { cn } from "@/lib/utils";

const control = "grid size-9 place-items-center rounded-lg text-muted-foreground hover:bg-hover hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring [@media(pointer:coarse)]:size-11";

export function ReplyActions({ content, playing, loading, onPlay }: {
  content: string;
  playing: boolean;
  loading: boolean;
  onPlay?: () => void;
}) {
  const [notice, setNotice] = useState("");
  const timer = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  const copied = notice === "Reply copied.";
  const playLabel = loading ? "Loading reply audio" : playing ? "Stop reply audio" : "Play reply aloud";

  async function copy() {
    try {
      await navigator.clipboard.writeText(content);
      setNotice("Reply copied.");
    } catch {
      setNotice("Could not copy the reply.");
    }
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => setNotice(""), 2000);
  }

  return (
    <div role="group" aria-label="Reply actions" className="reply-actions flex items-center gap-0.5">
      <button type="button" aria-label="Copy reply" title={copied ? "Copied" : "Copy reply"} onClick={copy} className={control}>
        {copied ? <Check className="size-4 text-ok" aria-hidden="true" /> : <Copy className="size-4" aria-hidden="true" />}
      </button>
      <span className="sr-only" role="status">{notice}</span>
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
