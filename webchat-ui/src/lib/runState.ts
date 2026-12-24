import { meterOf, parseTokens, readContext, type ContextFigure } from "@/lib/contextMeter";
import { normalizeTodos } from "@/lib/todos";
import type { StreamEvent, TodoItem } from "@/types";
import { compaction } from "@contracts/texts.json";

/**
 * What the page knows of a run from its stream: where it waits, the window's last figure and what
 * the call streaming now has added, the todo list. A pure reducer over the events, so the page's
 * handling of a recorded run is tested without a browser.
 */
export interface RunState {
  /** The last event number applied; an event at or before it is one already seen. */
  seq: number;
  /** In line for the first model turn: 1 is next. None once the run has had it. */
  queuedPlace: number | null;
  /** When the run began to wait for the model between its own calls (ms), if it does. */
  modelBusySince: number | null;
  /** The model server is still loading the model. */
  starting: boolean;
  /** The model call the progress events count (the call's number in the request). */
  step: number;
  /** Tokens the current call has written so far. */
  streamed: number;
  context: ContextFigure | null;
  turns: number | undefined;
  todos: TodoItem[];
  resumed: number;
  /** What the run is compacting while it does ("Compacting the run's notes"), else null. */
  compacting: string | null;
  /** From the `run` event of a follow. */
  run: { chat: string; title: string; started_at: number; request?: string } | null;
}

/** Legacy producers can still emit speculative prose. Only the final answer is safe there. */
export function acceptedText(event: StreamEvent): string {
  return event.type === "text" && event.accepted === true && typeof event.text === "string" ? event.text : "";
}

export function initialRun(): RunState {
  return {
    seq: 0, queuedPlace: null, modelBusySince: null, starting: false, step: 0, streamed: 0,
    context: null, turns: undefined, todos: [], resumed: 0, compacting: null, run: null,
  };
}

/** Events that show the request has had its model turn (or is past needing one). */
const PAST_THE_LINE = new Set<StreamEvent["type"]>([
  "started", "waiting", "step", "text", "audio", "done", "stopped", "error",
  "context", "compacted", "todos", "resumed",
]);

/** Events that show that the model is there, or that the run has ended without it. */
const HAS_STARTED = new Set<StreamEvent["type"]>([
  "step", "progress", "text", "context", "queued", "model_wait", "done", "stopped", "error",
]);

/** Events after which a compaction is over: its own end, or the run going on. */
const ENDS_COMPACTING = new Set<StreamEvent["type"]>([
  "compacted", "step", "text", "done", "stopped", "error", "resumed",
]);

/**
 * The event's place in its run, if it has one. A piece of speech has none: its `seq` is its place
 * in the reply's speech (`runs.py`, `Run.emit`).
 */
export function runSeq(event: StreamEvent): number | null {
  return typeof event.seq === "number" && event.type !== "audio" ? event.seq : null;
}

export function reduceRun(state: RunState, event: StreamEvent, now: number): RunState {
  const seq = runSeq(event);
  if (seq !== null) {
    if (seq <= state.seq) return state;
    state = { ...state, seq };
  }
  if (PAST_THE_LINE.has(event.type) && state.queuedPlace !== null) state = { ...state, queuedPlace: null };
  if (state.compacting !== null && ENDS_COMPACTING.has(event.type) && !(event.type === "step" && event.kind === "status")) {
    state = { ...state, compacting: null };
  }
  if (state.starting && HAS_STARTED.has(event.type)) state = { ...state, starting: false };
  switch (event.type) {
    case "waiting":
      return { ...state, starting: true };
    case "progress":
      return event.phase === "compacting" ? { ...state, compacting: compaction.running } : state;
    case "queued": {
      const place = Number.isInteger(event.place) && (event.place ?? 0) > 0 ? event.place! : 1;
      return { ...state, queuedPlace: place };
    }
    case "model_wait":
      if (event.waiting === true) return { ...state, queuedPlace: null, modelBusySince: state.modelBusySince ?? now };
      return state.modelBusySince === null ? state : { ...state, modelBusySince: null };
    case "context":
    case "done": {
      const figure = readContext(event);
      if (!figure) return state;
      const { turns, ...reported } = figure;
      return { ...state, context: reported, streamed: 0, turns: turns ?? state.turns };
    }
    case "compacted": {
      const after = event.after;
      if (!state.context || typeof after !== "number" || !Number.isSafeInteger(after) || after < 0) return state;
      return { ...state, context: { ...state.context, used: after, estimated: event.estimated === true }, streamed: 0 };
    }
    case "todos":
      return { ...state, todos: normalizeTodos(event.todos) };
    case "resumed":
      return { ...state, resumed: state.resumed + 1 };
    case "run":
      if (typeof event.chat !== "string" || typeof event.started_at !== "number") return state;
      return {
        ...state,
        run: {
          chat: event.chat,
          title: event.title ?? "",
          started_at: event.started_at,
          ...(event.request ? { request: event.request } : {}),
        },
      };
    case "step": {
      if (event.kind === "status") {
        return typeof event.label === "string" && event.label ? { ...state, compacting: event.label } : state;
      }
      // The run is writing again, so any wait for the model is over.
      const next = state.modelBusySince === null ? state : { ...state, modelBusySince: null };
      if (event.kind !== "progress") return next;
      const tokens = parseTokens(event.tokens);
      const call = typeof event.step === "number" && event.step > 0 ? event.step : next.step;
      const fresh = call !== next.step;
      // Within one call the count only grows; a smaller one is the same call changing what it writes.
      const streamed = Math.max(fresh ? 0 : next.streamed, tokens ?? 0);
      return { ...next, step: call, streamed };
    }
    case "text":
      return state.modelBusySince === null ? state : { ...state, modelBusySince: null };
    default:
      return state;
  }
}

/** The meter's figure now: the last report plus what the current call has streamed. */
export function meterNow(state: RunState): { used: number; window: number; estimated: boolean } | null {
  return meterOf(state.context, state.streamed);
}
