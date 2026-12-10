import * as React from "react";
import { Ear, Mic, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import type { HandsFreeView } from "@/lib/useHandsFree";
import { cn } from "@/lib/utils";

/** What the microphone is doing, in words: dictating, or listening hands-free. */
export type Voice =
  | HandsFreeView
  | { kind: "dictating"; seconds: number }
  | { kind: "finishing" };

const clock = (seconds: number) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;

/** The line's words, said to a screen reader when they change; null when there is nothing to say. */
export function voiceWords(voice: Voice, phrases: string[]): React.ReactNode {
  switch (voice.kind) {
    case "off":
    case "held":
    case "failed":
      return null;
    case "dictating":
      return "Listening. Select the microphone again to finish, or send.";
    case "finishing":
      return "Writing down the last words…";
    case "untouched":
      return "Select anywhere on the page to start listening.";
    case "elsewhere":
      return "Another tab is listening. Come back to this one to listen here.";
    case "loading":
      return "Getting ready to listen…";
    case "listening":
      return (
        <>
          Say{" "}
          {phrases.map((phrase, i) => (
            <React.Fragment key={phrase}>
              {i ? " or " : null}
              {/* A translated page must not translate what has to be said. */}
              <span translate="no">“{phrase}”</span>
            </React.Fragment>
          ))}
          , then your request.
        </>
      );
    case "hearing":
      return "Listening to your request…";
  }
}

/** The line above the message box while the microphone is on. */
export function VoiceLine({ voice, phrases, onCancel }: {
  voice: Voice;
  phrases: string[];
  onCancel: () => void;
}) {
  const words = voiceWords(voice, phrases);
  const live = voice.kind === "dictating" || voice.kind === "hearing";
  const Icon = voice.kind === "dictating" || voice.kind === "finishing" ? Mic : Ear;
  // One element for good, so a screen reader that watches it hears words put into it.
  return (
    <div className={cn(words && "mb-2 flex min-h-9 items-center gap-2 px-1 text-sm text-muted-foreground")}>
      {words ? (
        <span
          aria-hidden="true"
          className={cn(
            "inline-grid size-6 shrink-0 place-items-center rounded-full",
            live ? "bg-destructive text-destructive-foreground motion-safe:animate-pulse" : "bg-subtle",
          )}
        >
          <Icon className="size-3.5" />
        </span>
      ) : null}
      <span role="status" className={cn("min-w-0 flex-1", voice.kind === "hearing" && voice.words && "sr-only")}>
        {words}
      </span>
      {voice.kind === "hearing" && voice.words ? (
        <span dir="auto" aria-hidden="true" className="line-clamp-2 min-w-0 flex-1 text-foreground">
          {voice.words}
        </span>
      ) : null}
      {voice.kind === "dictating" ? (
        <span aria-hidden="true" className="shrink-0 tabular-nums">{clock(voice.seconds)}</span>
      ) : null}
      {voice.kind === "loading" ? (
        <progress
          aria-label="Wake word download"
          max={1}
          value={voice.share}
          className="voice-progress h-1.5 w-24 shrink-0"
        />
      ) : null}
      {voice.kind === "hearing" ? (
        <Button variant="secondary" size="xs" onClick={onCancel} className="shrink-0" title="Cancel this request (Esc)">
          <X className="size-3" aria-hidden="true" />
          <span>Cancel</span>
        </Button>
      ) : null}
    </div>
  );
}
