import * as ort from "onnxruntime-web/wasm";
import {
  RATE,
  SileroVadStream,
  VAD_CHUNK,
  VAD_CONTEXT,
  VadBurstGate,
  type Session,
  type Tensor,
} from "@/lib/wakeModel";

/** Runs public MIT Silero VAD off the main thread and emits ONLY speech bursts. */

export interface VadConfig {
  thresh: number;
  neg_thresh: number;
  pre_roll_s: number;
  hangover_s: number;
}

export interface WakeSetup {
  engine: ArrayBuffer; // ONNX Runtime's WebAssembly, gzipped
  vadModel: ArrayBuffer; // Public MIT silero_vad.onnx
  vad: VadConfig;
}

/** To the worker: setup once, then PCM chunks; null resets VAD buffers. */
export type ToWake = WakeSetup | Int16Array<ArrayBuffer> | null;

/** From the worker: ready, VAD burst events to stream to `/api/wake-listen`, or failed. */
export type FromWake =
  | { type: "ready" }
  | { type: "burst_start" }
  | { type: "burst_audio"; samples: Int16Array<ArrayBuffer> }
  | { type: "burst_end" }
  | { type: "failed" };

const tell = (message: FromWake, transfer: Transferable[] = []) =>
  postMessage(message, { transfer });

let vad: SileroVadStream | null = null;
let gate: VadBurstGate | null = null;
let pending = new Int16Array(0);

async function setUp(setup: WakeSetup): Promise<void> {
  const engine = new Blob([setup.engine]).stream().pipeThrough(new DecompressionStream("gzip"));
  ort.env.wasm.numThreads = 1;
  ort.env.wasm.wasmBinary = await new Response(engine).arrayBuffer();
  const session = await ort.InferenceSession.create(setup.vadModel, { executionProviders: ["wasm"] });
  const makeInput = (samples: Float32Array): Tensor =>
    new ort.Tensor("float32", samples, [1, VAD_CONTEXT + VAD_CHUNK]);
  const makeState = (zeros: Float32Array): Tensor => new ort.Tensor("float32", zeros, [2, 1, 128]);
  const sr: Tensor = new ort.Tensor("int64", BigInt64Array.from([BigInt(RATE)]), []);
  vad = new SileroVadStream(session as Session, makeInput, makeState, sr);
  gate = new VadBurstGate({
    thresh: setup.vad.thresh,
    negThresh: setup.vad.neg_thresh,
    preRollS: setup.vad.pre_roll_s,
    hangoverS: setup.vad.hangover_s,
  });
  pending = new Int16Array(0);
  tell({ type: "ready" });
}

function reset(): void {
  vad?.reset();
  gate?.reset();
  pending = new Int16Array(0);
}

async function hear(piece: Int16Array): Promise<void> {
  if (!vad || !gate) return;
  const combined = new Int16Array(pending.length + piece.length);
  combined.set(pending, 0);
  combined.set(piece, pending.length);
  let offset = 0;
  for (; offset + VAD_CHUNK <= combined.length; offset += VAD_CHUNK) {
    const chunk = combined.slice(offset, offset + VAD_CHUNK);
    const floats = new Float32Array(VAD_CHUNK);
    for (let i = 0; i < VAD_CHUNK; i++) floats[i] = chunk[i] / 32768;
    const prob = await vad.probability(floats);
    for (const event of gate.feed(chunk, prob)) {
      if (event.type === "burst_start") tell({ type: "burst_start" });
      else if (event.type === "burst_end") tell({ type: "burst_end" });
      else tell({ type: "burst_audio", samples: event.samples }, [event.samples.buffer]);
    }
  }
  pending = combined.slice(offset);
}

let turn = Promise.resolve();
addEventListener("message", ({ data }: MessageEvent<ToWake>) => {
  turn = turn
    .then(async () => {
      if (data === null) reset();
      else if (data instanceof Int16Array) await hear(data);
      else await setUp(data);
    })
    .catch(() => tell({ type: "failed" }));
});
