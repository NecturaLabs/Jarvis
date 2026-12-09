import type { StreamEvent } from "@/types";

/**
 * Read a reply's stream, one JSON event per line, handing each to `onEvent`. `onReader` is given a
 * way to cut the read short (a phone coming back from sleep, a connection gone quiet): the read
 * then ends as if the server had closed the stream.
 */
export async function readReplyStream(
  response: Response,
  onEvent: (event: StreamEvent) => void,
  onReader?: (cut: () => void) => void,
): Promise<void> {
  if (!response.body) throw new Error("This browser couldn’t open the reply.");
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  onReader?.(() => void reader.cancel().catch(() => undefined));
  let pending = "";
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      pending += value;
      const lines = pending.split("\n");
      pending = lines.pop() ?? "";
      for (const line of lines) {
        if (line) onEvent(JSON.parse(line) as StreamEvent);
      }
    }
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}
