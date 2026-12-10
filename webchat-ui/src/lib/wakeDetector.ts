import type { Detector } from "@/lib/handsFree";
import { wakeSetup, type WakeWord } from "@/lib/wakeFiles";
import type { FromWake, ToWake } from "@/wakeWorker";

/** Listen for `words` in a worker of the page. */
export async function openDetector(
  words: WakeWord[],
  onWake: (at: number) => void,
  onFail: () => void,
  onShare: (share: number) => void,
): Promise<Detector> {
  const setup = await wakeSetup(words, onShare);
  const worker = new Worker(new URL("../wakeWorker.ts", import.meta.url), { type: "module" });
  const tell = (message: ToWake, moved: Transferable[] = []) => worker.postMessage(message, moved);
  return new Promise((resolve, reject) => {
    const broken = () => {
      worker.terminate();
      reject(new Error("wake word"));
      onFail();
    };
    worker.onerror = broken;
    worker.onmessage = ({ data }: MessageEvent<FromWake>) => {
      if (data.type === "wake") onWake(data.at);
      else if (data.type === "failed") broken();
      else {
        resolve({
          feed: (piece) => tell(piece),
          reset: () => tell(null),
          close: () => worker.terminate(),
        });
      }
    };
    tell(setup, [setup.engine, ...setup.models.map((model) => model.data)]);
  });
}
