import { service } from "@contracts/texts.json";
import type { Profile, StreamEvent } from "@/types";

// Gateway failures and Cloudflare origin/tunnel outages, not application or auth errors.
const UNAVAILABLE_STATUSES = new Set([502, 503, 504, 521, 522, 523, 524, 530]);

export const MAINTENANCE = service.maintenance;

export const OFFLINE = "You’re offline. Check your network and try again.";

/** Whether this device is known to have no network: only then is a failure put down to it. */
export const isOffline = (): boolean => globalThis.navigator?.onLine === false;

/** Why the server could not be reached, and what became of what the person was doing. */
export const unreachableWords = (kept: string): string =>
  `${isOffline() ? "You’re offline." : "Jarvis is under maintenance."} ${kept}`;

export class ServiceUnavailableError extends Error {}

/** Whether a response means the backend or its tunnel is down, not that the request was wrong. */
export function isUnavailable(status: number): boolean {
  return UNAVAILABLE_STATUSES.has(status);
}

/** Whether the browser could not reach the API at all (`call` keeps the TypeError as the cause). */
function couldNotReach(error: unknown): boolean {
  return error instanceof TypeError || (error instanceof ServiceUnavailableError && error.cause instanceof TypeError);
}

/**
 * A request's failure as the person should read it. A gateway that answered 5xx is the server being
 * down: maintenance. A request the browser could not send says `whenUnreachable` (what the action
 * left undone and what to do). Without such words it is this device being offline, or maintenance.
 */
export function failureText(error: unknown, fallback: string, whenUnreachable: string = isOffline() ? OFFLINE : MAINTENANCE): string {
  // Fetch, and reading a streamed body, reject with a TypeError ("Load failed", "Failed to
  // fetch") when the browser cannot reach the API or the connection drops.
  if (couldNotReach(error)) return whenUnreachable;
  if (error instanceof ServiceUnavailableError) return MAINTENANCE;
  return error instanceof Error ? error.message : fallback;
}

/** Why a run ended in an error, with the reference its lines in the server's log can be found by. */
export function runFailure(event: Pick<StreamEvent, "error" | "reference">): string {
  const words = event.error || "Jarvis couldn’t finish that reply.";
  return event.reference ? `${words} (Reference ${event.reference})` : words;
}

/** How long the server may take to begin its answer: a lost connection can look open for minutes. */
const ANSWER_WITHIN_MS = 20_000;

export async function loadInitialProfile(
  request: (signal: AbortSignal) => Promise<Response>, within = ANSWER_WITHIN_MS,
): Promise<Profile> {
  let response: Response;
  const limit = new AbortController();
  const timer = setTimeout(() => limit.abort(), within);
  try {
    response = await request(limit.signal);
  } catch (error) {
    // Fetch rejects with a TypeError when the browser cannot reach the API.
    // Keep the catch around Fetch only, so invalid JSON is not an outage.
    if (error instanceof TypeError || limit.signal.aborted) {
      throw new ServiceUnavailableError("Jarvis is under maintenance.", { cause: error });
    }
    throw error;
  } finally {
    clearTimeout(timer);
  }
  if (UNAVAILABLE_STATUSES.has(response.status)) {
    throw new ServiceUnavailableError("Jarvis is under maintenance.");
  }
  if (!response.ok) throw new Error("Couldn’t load Jarvis Chat.");
  return (await response.json()) as Profile;
}

/** The send was refused because Jarvis is working in another chat of the profile. */
export class BusyChatError extends Error {
  readonly chat: string;

  constructor(message: string, chat: string) {
    super(message);
    this.chat = chat;
  }
}

/** Whether a failure is the connection, not the server's answer: worth following the run again. */
export function isTransient(error: unknown): boolean {
  return error instanceof TypeError || error instanceof ServiceUnavailableError;
}
