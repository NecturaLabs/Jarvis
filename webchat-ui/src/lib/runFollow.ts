import { run_end } from "@contracts/choices.json";
import { run as words } from "@contracts/texts.json";
import { valuesOf } from "@/lib/choices";
import { runSeq } from "@/lib/runState";
import { isTransient } from "@/lib/connection";
import { readReplyStream } from "@/lib/replyStream";
import type { StreamEvent } from "@/types";

const ENDS = new Set<StreamEvent["type"]>(valuesOf(run_end));
/** How long to wait before each new try, in ms; the last one repeats. */
const DELAYS = [1000, 2000, 4000, 8000, 15000];
/** Looks for a run the server does not list yet, as it picks up the work after a restart. */
const NOT_THERE_TRIES = 4;
const NOT_THERE_WAIT = 3000;

/** Sleep `ms`, or less when the tab is shown again or the network is back. */
export function wakeableSleep(ms: number): Promise<void> {
  return new Promise((resolve) => {
    const done = () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", onShown);
      window.removeEventListener("online", done);
      resolve();
    };
    const onShown = () => {
      if (!document.hidden) done();
    };
    const timer = window.setTimeout(done, ms);
    document.addEventListener("visibilitychange", onShown);
    window.addEventListener("online", done);
  });
}

export interface StreamRunOptions {
  request?: string;
  /** Open the stream of the chat's run: the events after `after`. */
  follow: (after: number) => Promise<Response>;
  /** Called with each event once. An error it throws ends the run and is not followed. */
  onEvent: (event: StreamEvent) => void;
  sleep?: (ms: number) => Promise<void>;
  /** The link to the server was lost, or is back. */
  onLink?: (state: "lost" | "back") => void;
  /** Hands over a way to cut the current read, so the stream is followed again from the last seq. */
  onReader?: (cut: () => void) => void;
}

class NotThereYet extends Error {}

/**
 * Deliver a run's events however the connection behaves. `first` is the stream a send opened (or
 * null to follow a run from its start). When a stream drops, or ends before the run does, the
 * run is followed again from the last event number seen, with a growing wait while the server
 * cannot be reached, and events seen before are not delivered twice. A server that numbers no
 * events cannot be followed, so a drop there is an error as before.
 */
export async function streamRun(first: Response | null, options: StreamRunOptions): Promise<void> {
  const sleep = options.sleep ?? wakeableSleep;
  let last = 0;
  let numbered = false;
  let ended = false;
  let stopped = false;
  let cutReader: (() => void) | undefined;
  let linkLost = false;
  let drops = 0;
  let notThere = 0;
  let following = first === null;
  let fromApp: { error: unknown } | null = null;

  let expected = options.request;
  const deliver = (event: StreamEvent) => {
    // Speech may trail a completed answer. Nothing follows a stop.
    if (stopped || (ended && event.type !== "audio")) return;
    if (event.request && (event.type === "run" || event.type === "done" || event.type === "stopped")) {
      if (expected && expected !== event.request) throw new Error("This request ended. Reopen the chat to see its reply.");
      expected = event.request;
      if (event.type === "run" && event.chat) numbered = true;
    }
    const seq = runSeq(event);
    if (seq !== null) {
      numbered = true;
      if (seq <= last) return;
      last = seq;
    }
    if (following && event.type === "error" && event.error === words.none && notThere < NOT_THERE_TRIES && last > 0) {
      notThere += 1;
      throw new NotThereYet();
    }
    if (linkLost) {
      linkLost = false;
      options.onLink?.("back");
    }
    drops = 0;
    if (event.type === "stopped") {
      stopped = true;
      cutReader?.();
    }
    if (ENDS.has(event.type)) ended = true;
    try {
      options.onEvent(event);
    } catch (error) {
      fromApp = { error };
      throw error;
    }
  };

  const lose = async () => {
    if (!linkLost) {
      linkLost = true;
      options.onLink?.("lost");
    }
    drops += 1;
    await sleep(DELAYS[Math.min(drops, DELAYS.length) - 1]!);
  };

  let response = first;
  for (;;) {
    if (response === null) {
      try {
        response = await options.follow(last);
      } catch (error) {
        if (!isTransient(error)) throw error;
        await lose();
        continue;
      }
    }
    following = true;
    let cut: unknown;
    try {
      await readReplyStream(response, deliver, (cut) => {
        cutReader = cut;
        options.onReader?.(cut);
      });
    } catch (error) {
      if (error instanceof NotThereYet) {
        response = null;
        await sleep(NOT_THERE_WAIT);
        continue;
      }
      if (fromApp !== null && (fromApp as { error: unknown }).error === error) throw error;
      if (!isTransient(error)) throw error;
      cut = error;
    }
    response = null;
    if (ended) return;
    // Without event numbers there is nowhere to follow from: a drop is an error, an end is an end.
    if (!numbered) {
      if (cut) throw cut;
      return;
    }
    await lose();
  }
}
