import { speech_detector } from "@contracts/limits.json";
import { call } from "@/lib/api";
import { vadConfig, type VadConfig } from "@/lib/wakeModel";
import type { WakeSetup } from "@/wakeWorker";

/** Server-side wake-listen metadata (`GET /api/wake`): never carries private model weights. */
export interface WakeInfo {
  available: boolean;
  phrases: string[];
  vad: VadConfig;
}

const KEPT = "jarvis-vad-model";

/** Whether server-side wake listening is available and which phrases it hears. */
export async function wakeInfo(): Promise<WakeInfo> {
  const answer = await call("/api/wake");
  if (!answer.ok) throw new Error("wake info");
  const data = (await answer.json()) as Partial<WakeInfo>;
  return {
    available: Boolean(data.available),
    phrases: Array.isArray(data.phrases) ? data.phrases.map(String) : [],
    vad: vadConfig(data.vad),
  };
}

/**
 * Fetch the ONNX Runtime WebAssembly engine and the public MIT Silero VAD model. Only the model this
 * page was built for is used, wherever it came from: a kept copy of another one is fetched again.
 * Private wake-word `.onnx` weights never leave the server.
 */
export async function vadSetup(
  vad: VadConfig,
  onShare: (share: number) => void,
): Promise<WakeSetup> {
  const kept = await caches.open(KEPT).catch(() => null);
  let done = 0;
  const mark = () => onShare(++done / 2);

  const engineJob = (async () => {
    const response = await fetch("/wake-engine.wasm.gz");
    if (!response.ok) throw new Error(`vad engine: ${response.status}`);
    const data = await response.arrayBuffer();
    mark();
    return data;
  })();

  const modelJob = (async () => {
    const cacheKey = "/vad/silero_vad.onnx";
    const cached = await kept?.match(cacheKey);
    const known = await cached?.arrayBuffer();
    if (known && (await hashOf(known)) === speech_detector.sha256) {
      mark();
      return known;
    }
    const response = await call("/api/vad/model");
    if (!response.ok) throw new Error(`vad model: ${response.status}`);
    const data = await response.arrayBuffer();
    if ((await hashOf(data)) !== speech_detector.sha256) throw new Error("not the known VAD model");
    await kept?.put(cacheKey, new Response(data)).catch(() => {});
    mark();
    return data;
  })();

  const [engine, vadModel] = await Promise.all([engineJob, modelJob]);
  return { engine, vadModel, vad };
}

async function hashOf(data: ArrayBuffer): Promise<string> {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", data));
  return Array.from(digest, (byte) => byte.toString(16).padStart(2, "0")).join("");
}
