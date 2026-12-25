import type { run_end } from "@contracts/choices.json";
import type { BusySendMode, ComposerSendMode, QueueItem, QueueView, StreamEvent } from "@/types";

/** The queue of a chat with nothing waiting. */
export const EMPTY_QUEUE: QueueView = { items: [], held: false };

/** A run the server started by itself (from the queue), to be followed. */
export interface RunRef {
  chat: string;
  request: string;
}

function isRecord(raw: unknown): raw is Record<string, unknown> {
  return typeof raw === "object" && raw !== null && !Array.isArray(raw);
}

function readItems(raw: unknown): QueueItem[] {
  if (!Array.isArray(raw)) return [];
  const items: QueueItem[] = [];
  for (const item of raw) {
    if (isRecord(item) && typeof item.id === "string" && typeof item.text === "string" && item.text.trim()) {
      items.push({ id: item.id, text: item.text, ...(item.kind === "compact" || item.kind === "woken" ? { kind: item.kind } : {}) });
    }
  }
  return items;
}

/** Read a queue as the server sends it; anything else is an empty queue. */
export function readQueue(raw: unknown): QueueView {
  if (!isRecord(raw)) return EMPTY_QUEUE;
  const items = readItems(raw.items);
  return items.length ? { items, held: raw.held === true } : EMPTY_QUEUE;
}

/** The queue a run's `queue` event carries. */
export function queueFromEvent(event: Pick<StreamEvent, "items" | "held">): QueueView {
  return readQueue({ items: event.items, held: event.held });
}

export function sameQueue(a: QueueView, b: QueueView): boolean {
  return a.held === b.held && a.items.length === b.items.length &&
    a.items.every((item, i) => item.kind === b.items[i]!.kind && item.id === b.items[i]!.id && item.text === b.items[i]!.text);
}

/** Whether the queue's first message goes out as soon as nothing runs: it has messages and is not held. */
export function waitsForRun(queue: QueueView): boolean {
  return queue.items.length > 0 && !queue.held;
}

/** A chat's queue after its reply failed: the server holds it, so the page says so. */
export function heldAfterError(queue: QueueView): QueueView {
  return queue.items.length ? { items: queue.items, held: true } : queue;
}

export type RunEnd = keyof typeof run_end | "";

/**
 * Whether the page follows the run the server starts next in the chat: after a reply that is done
 * or was stopped, when messages wait or steers the request never read are sent as the next one.
 */
export function followNext({ end, queue, unreadSteers }: { end: RunEnd; queue: QueueView; unreadSteers: number }): boolean {
  return (end === "done" || end === "stopped") && (waitsForRun(queue) || unreadSteers > 0);
}

export type BusyRoute = "command" | BusySendMode | ComposerSendMode;

/** What words typed while a reply runs do: a command runs at once, a run elsewhere is only waited for. */
export function busyRoute({ isCommand, elsewhere, mode, canSteer = true }: {
  isCommand: boolean; elsewhere: boolean; mode: BusySendMode | ComposerSendMode; canSteer?: boolean;
}): BusyRoute {
  if (isCommand) return "command";
  if (elsewhere || (mode === "steer" && !canSteer)) return "queue";
  return mode;
}

/** Where a queued message goes: the chat when known, else the running request's chat, else a new chat. */
export function queueTarget({ chat, request }: { chat?: string; request?: string | null }): { chat: string } | { request: string } | Record<string, never> {
  if (chat) return { chat };
  if (request) return { request };
  return {};
}

function readRun(raw: unknown): RunRef | null {
  return isRecord(raw) && typeof raw.chat === "string" && raw.chat && typeof raw.request === "string"
    ? { chat: raw.chat, request: raw.request }
    : null;
}

export type SteerAnswer =
  | { kind: "joined"; id?: string }
  | { kind: "queued"; chat: string; queue: QueueView }
  | { kind: "send" };

/** What `/api/steer` said: taken, put first in a chat's queue, or no run at all (send it as a new message). */
export function steerAnswer(raw: unknown): SteerAnswer {
  if (!isRecord(raw)) return { kind: "send" };
  if (raw.steered === true) return { kind: "joined", ...(typeof raw.id === "string" ? { id: raw.id } : {}) };
  if (typeof raw.chat === "string" && raw.chat) return { kind: "queued", chat: raw.chat, queue: readQueue(raw.queue) };
  return { kind: "send" };
}

export interface AddAnswer {
  chat: string;
  queue: QueueView;
  run: RunRef | null;
}

/** What `/api/queue/add` said: the chat, its queue, and the run the server started at once. */
export function addAnswer(raw: unknown): AddAnswer | null {
  if (!isRecord(raw) || typeof raw.chat !== "string" || !raw.chat) return null;
  return { chat: raw.chat, queue: readQueue(raw.queue), run: readRun(raw.run) };
}

export type SendNowAnswer =
  | { kind: "interrupted"; queue: QueueView }
  | { kind: "steered"; queue: QueueView }
  | { kind: "waits"; queue: QueueView }
  | { kind: "run"; run: RunRef; queue: QueueView };

/** What `/api/queue/send` said: joined the run, stays first in the queue, or started a run. */
export function sendNowAnswer(raw: unknown): SendNowAnswer {
  const queue = isRecord(raw) ? readQueue(raw.queue) : EMPTY_QUEUE;
  const run = isRecord(raw) ? readRun(raw.run) : null;
  if (run) return { kind: "run", run, queue };
  if (isRecord(raw) && raw.interrupted === true) return { kind: "interrupted", queue };
  return { kind: isRecord(raw) && raw.steered === true ? "steered" : "waits", queue };
}

/** What a stop says when it stopped nothing: silent for the page's own request, else that nothing ran. */
export function stopNote(stopped: boolean, ownSend: boolean): string {
  return stopped || ownSend ? "" : "Nothing was running.";
}

/**
 * Whether a followed reply that failed before it made anything gives its words back to the box. A
 * message the queue started is first in the chat's paused queue again, so the box would hold it twice.
 */
export function restoresAfterFailedFollow(words: string, queue: QueueView): boolean {
  return words.trim() !== "" && !queue.items.some((item) => item.text === words);
}

/**
 * What a steer the server found no run for does. Once the page's own run is over it is sent as a new
 * message; while the page still waits for its run's end, sending would steer again, so it goes back to
 * the box.
 */
export function refusedSteer({ stillRunning }: { stillRunning: boolean }): "send" | "restore" {
  return stillRunning ? "restore" : "send";
}
