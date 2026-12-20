import { readReplyStream } from "@/lib/api";
import { MAINTENANCE, ServiceUnavailableError } from "@/lib/connection";

/**
 * Stream a saved reply's speech, handing each piece (base64, of its `mime`) to `onPiece` as it arrives: the
 * server sends what is spoken already at once, then each piece as it is spoken, so playing
 * starts at the first. A reply already kept comes as one `whole` recording. A phone drops a connection when it suspends the page or changes network,
 * and the browser then rejects with its own words ("Load failed"): such a drop is tried once
 * more, skipping the pieces already given, and a connection that stays down is reported as the
 * site being unreachable.
 */
export async function streamReplyAudio(
  request: () => Promise<Response>,
  onPiece: (data: string, whole: boolean, mime: string) => void,
): Promise<void> {
  let given = 0;
  for (let attempt = 0; ; attempt++) {
    try {
      const response = await request();
      await readReplyStream(response, (event) => {
        if (event.type === "audio" && event.data) {
          const seq = typeof event.seq === "number" ? event.seq : given;
          if (seq < given) return;
          given = seq + 1;
          onPiece(event.data, event.whole === true, event.mime || "audio/wav");
        } else if (event.type === "error") {
          throw new Error(event.error || "Jarvis couldn’t speak this reply.");
        }
      });
      return;
    } catch (error) {
      const dropped = error instanceof TypeError || error instanceof ServiceUnavailableError;
      if (!dropped) throw error;
      if (attempt > 0) throw new ServiceUnavailableError(MAINTENANCE, { cause: error });
    }
  }
}

/** How many kept replies' speech a page holds for playing again, the oldest let go first. */
export const KEPT_AUDIO_REPLIES = 12;

/**
 * The key a kept reply's speech is held under: its chat, turn and words, as a long chat keeps only
 * its newest turns and a turn's number can come to name another reply. None when the words are not
 * known, so nothing is held that another reply could be played from.
 */
export function keptAudioKey(chat: string, turn: number, reply: string): string | null {
  return reply ? `${chat}:${turn}:${reply}` : null;
}

/** Keep a kept reply's speech for playing it again, holding at most `KEPT_AUDIO_REPLIES`. */
export function rememberKeptAudio(kept: Map<string, Blob>, key: string, audio: Blob): void {
  kept.delete(key);
  kept.set(key, audio);
  for (const oldest of kept.keys()) {
    if (kept.size <= KEPT_AUDIO_REPLIES) break;
    kept.delete(oldest);
  }
}

export type SpeakTarget = {
  request?: string;
  reply?: string;
};

/**
 * Resolve the stable request ID and reply text for `/api/speak`, preferring explicit
 * completion data over `messages` so fallback playback works before the reveal animation settles.
 */
export function resolveSpeakTarget(
  messages: ReadonlyArray<{ role: string; turn?: number; request?: string; content: string }>,
  turn: number,
  override?: SpeakTarget,
): { request: string | undefined; reply: string } {
  const selected = messages.find((m) => m.role === "assistant" && m.turn === turn);
  return {
    request: override?.request ?? selected?.request,
    reply: override?.reply ?? selected?.content ?? "",
  };
}

/**
 * Follows the numbers of a running reply's pieces of speech (from 0, without a gap), which the
 * server sends once: a page that was away meanwhile missed some.
 */
export class SpeechPieces {
  private next = 0;
  private gap = false;
  private away = false;

  /** Take piece `seq`; false once a piece before it was missed. */
  take(seq: number): boolean {
    if (seq !== this.next) this.gap = true;
    this.next = seq + 1;
    this.away = false;
    return !this.gap;
  }

  /** The connection went down: what is spoken until it is back is missed. */
  lost(): void {
    this.away = true;
  }

  /** A new answer is spoken from here on. */
  restart(): void {
    this.gap = false;
  }

  /** Whether some of the speech may not have arrived. */
  get missed(): boolean {
    return this.gap || this.away;
  }
}
