import * as ort from "onnxruntime-web/wasm";
import { STEP, WakeStream, type Session, type Tensor } from "@/lib/wakeModel";

/** Scores the microphone's sound for the wake words, off the page's own thread. */

export interface WakeSetup {
  engine: ArrayBuffer; // ONNX Runtime's WebAssembly, gzipped
  models: { threshold: number; data: ArrayBuffer }[];
}
/** To the worker: the setup once, then sound; null forgets what was heard. */
export type ToWake = WakeSetup | Int16Array<ArrayBuffer> | null;
/** From it: ready, or a wake word that ended `at` this many samples after the last null. */
export type FromWake = { type: "ready" } | { type: "wake"; at: number } | { type: "failed" };

const tell = (message: FromWake) => postMessage(message);
let models: { threshold: number; stream: WakeStream }[] = [];
let held = new Float32Array(0);
let at = 0;

function zeros(session: ort.InferenceSession): Record<string, Tensor> {
  const state: Record<string, Tensor> = {};
  for (const input of session.inputMetadata) {
    if (!input.isTensor || input.name === "chunk") continue;
    const shape = input.shape.map(Number);
    const size = shape.reduce((product, length) => product * length, 1);
    state[input.name] = input.type === "int64"
      ? new ort.Tensor("int64", new BigInt64Array(size), shape)
      : new ort.Tensor("float32", new Float32Array(size), shape);
  }
  return state;
}

async function setUp(setup: WakeSetup): Promise<void> {
  const engine = new Blob([setup.engine]).stream().pipeThrough(new DecompressionStream("gzip"));
  ort.env.wasm.numThreads = 1; // more need a cross-origin isolated page
  ort.env.wasm.wasmBinary = await new Response(engine).arrayBuffer();
  models = await Promise.all(setup.models.map(async ({ threshold, data }) => {
    const session = await ort.InferenceSession.create(data, { executionProviders: ["wasm"] });
    const sound = (samples: Float32Array) => new ort.Tensor("float32", samples, [1, STEP]);
    return { threshold, stream: await WakeStream.open(session as Session, zeros(session), sound) };
  }));
  tell({ type: "ready" });
}

function forget(): void {
  for (const { stream } of models) stream.reset();
  held = new Float32Array(0);
}

async function hear(piece: Int16Array): Promise<void> {
  const sound = new Float32Array(held.length + piece.length);
  sound.set(held);
  for (let i = 0; i < piece.length; i++) sound[held.length + i] = piece[i] / 32768;
  let first = 0;
  for (; first + STEP <= sound.length; first += STEP) {
    const samples = sound.slice(first, first + STEP);
    at += STEP;
    let heard = false;
    for (const { threshold, stream } of models) heard = (await stream.step(samples)) >= threshold || heard;
    if (!heard) continue;
    forget();
    tell({ type: "wake", at });
    return;
  }
  held = sound.slice(first);
}

// One message after the other: a step awaits the engine, and the next needs its state.
let turn = Promise.resolve();
addEventListener("message", ({ data }: MessageEvent<ToWake>) => {
  turn = turn.then(async () => {
    if (data === null) {
      forget();
      at = 0;
    } else if (data instanceof Int16Array) await hear(data);
    else await setUp(data);
  }).catch(() => tell({ type: "failed" }));
});
