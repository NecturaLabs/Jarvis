import type { ContextState, StreamEvent } from "@/types";

/** The window's figure as a stream event reports it. */
export interface ContextFigure {
  used: number;
  window: number;
  estimated: boolean;
  turns?: number;
}

/**
 * The token count of a progress event: "842", or "1.2k" for a thousand and more (the server rounds
 * to a tenth of a thousand). Anything else is no figure.
 */
export function parseTokens(text: string | undefined): number | undefined {
  const match = /^(\d{1,8})$|^(\d{1,5}(?:\.\d)?)k$/u.exec(text ?? "");
  if (!match) return undefined;
  return match[1] !== undefined ? Number(match[1]) : Math.round(Number(match[2]) * 1000);
}

function whole(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

/** The context an event reports, at its top level (`context` events) or nested (a finished reply). */
export function readContext(event: StreamEvent): ContextFigure | null {
  const nested: Partial<ContextState> | undefined = event.context;
  const used = event.used ?? nested?.used;
  const window = event.window ?? nested?.window;
  if (!whole(used) || !whole(window) || window <= 0) return null;
  const turns = nested?.turns;
  return {
    used,
    window,
    estimated: (event.estimated ?? nested?.estimated) === true,
    ...(whole(turns) ? { turns } : {}),
  };
}

/**
 * What the meter shows while a model call writes: the last reported figure plus what the call has
 * streamed so far, kept inside the window. It is a sum, so it counts as approximate until the call
 * reports its own total.
 */
export function meterOf(
  reported: { used: number; window: number; estimated: boolean } | null,
  streamed: number,
): { used: number; window: number; estimated: boolean } | null {
  if (!reported) return null;
  if (streamed <= 0) return { used: reported.used, window: reported.window, estimated: reported.estimated };
  return {
    used: Math.min(reported.window, reported.used + streamed),
    window: reported.window,
    estimated: true,
  };
}

interface Clock<Timer> {
  now: () => number;
  set: (run: () => void, ms: number) => Timer;
  clear: (timer: Timer) => void;
}

export interface Throttled<Args extends unknown[]> {
  (...args: Args): void;
  /** Pass the call that is waiting, now. */
  flush: () => void;
  /** Drop the call that is waiting. */
  cancel: () => void;
}

/**
 * Pass at most one call every `ms`: the first at once, then the latest one when the interval is
 * over. The meter moves with a model call's output many times a second; this keeps it to one move.
 */
export function createThrottle<Args extends unknown[], Timer = ReturnType<typeof setTimeout>>(
  run: (...args: Args) => void,
  ms: number,
  clock: Clock<Timer> = {
    now: () => Date.now(),
    set: (fn, delay) => setTimeout(fn, delay) as Timer,
    clear: (timer) => clearTimeout(timer as ReturnType<typeof setTimeout>),
  },
): Throttled<Args> {
  let last = Number.NEGATIVE_INFINITY;
  let waiting: Args | null = null;
  let timer: Timer | null = null;
  const pass = (args: Args) => {
    last = clock.now();
    run(...args);
  };
  const drop = () => {
    if (timer !== null) clock.clear(timer);
    timer = null;
    waiting = null;
  };
  const throttled = ((...args: Args) => {
    const since = clock.now() - last;
    if (since >= ms && timer === null) {
      pass(args);
      return;
    }
    waiting = args;
    timer ??= clock.set(() => {
      timer = null;
      const next = waiting;
      waiting = null;
      if (next) pass(next);
    }, Math.max(0, ms - since));
  }) as Throttled<Args>;
  throttled.flush = () => {
    const next = waiting;
    drop();
    if (next) pass(next);
  };
  throttled.cancel = drop;
  return throttled;
}
