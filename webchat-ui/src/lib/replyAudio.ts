import { readReplyStream } from "@/lib/api";
import { MAINTENANCE, ServiceUnavailableError } from "@/lib/connection";

/**
 * Stream a saved reply's speech, handing each piece (base64 WAV) to `onPiece` as it arrives: the
 * server sends what is spoken already at once, then each piece as it is spoken, so playing
 * starts at the first. A reply already kept comes as one `whole` recording. A phone drops a connection when it suspends the page or changes network,
 * and the browser then rejects with its own words ("Load failed"): such a drop is tried once
 * more, skipping the pieces already given, and a connection that stays down is reported as the
 * site being unreachable.
 */
export async function streamReplyAudio(
  request: () => Promise<Response>,
  onPiece: (data: string, whole: boolean) => void,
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
          onPiece(event.data, event.whole === true);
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
