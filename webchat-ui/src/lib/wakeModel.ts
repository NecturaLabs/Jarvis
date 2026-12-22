import { audio, speech_burst, speech_detector, wake_listen } from "@contracts/limits.json";

/** Minimal ONNX Runtime session interface used by Silero VAD. */
export interface Tensor {
  data: ArrayLike<number | bigint>;
}
export interface Session {
  readonly outputNames: readonly string[];
  run(feeds: Record<string, Tensor>): Promise<Record<string, Tensor>>;
}

export const RATE = audio.rate_hz;
export const VAD_CHUNK = speech_detector.chunk_samples; // 32 ms at 16 kHz
export const VAD_CONTEXT = speech_detector.context_samples;

/** When a burst of speech starts and ends, as the server tunes it. */
export type VadConfig = typeof speech_burst;

/**
 * The server's tuning, within what is safe: it may make the microphone hear less, never stream
 * silence or keep more of what came before a burst.
 */
export function vadConfig(tuned: Partial<VadConfig> = {}): VadConfig {
  const vad = { ...speech_burst, ...tuned };
  const safe =
    vad.thresh >= speech_burst.thresh && vad.thresh <= 1 &&
    vad.neg_thresh >= speech_burst.neg_thresh && vad.neg_thresh <= vad.thresh &&
    vad.pre_roll_s >= 0 && vad.pre_roll_s <= speech_burst.pre_roll_s &&
    vad.hangover_s >= 0 && vad.hangover_s <= speech_burst.hangover_s;
  if (!safe) throw new Error("unsafe wake tuning");
  return vad;
}

/**
 * Silero VAD v6 runner over 512-sample chunks at 16 kHz with its 64-sample context prefix.
 */
export class SileroVadStream {
  private state: Tensor;
  private context = new Float32Array(VAD_CONTEXT);

  constructor(
    private readonly session: Session,
    private readonly makeInput: (samples: Float32Array) => Tensor,
    private readonly makeState: (zeros: Float32Array) => Tensor,
    private readonly sr: Tensor,
  ) {
    this.state = this.makeState(new Float32Array(2 * 1 * 128));
  }

  reset(): void {
    this.state = this.makeState(new Float32Array(2 * 1 * 128));
    this.context = new Float32Array(VAD_CONTEXT);
  }

  async probability(chunk: Float32Array): Promise<number> {
    const x = new Float32Array(VAD_CONTEXT + VAD_CHUNK);
    x.set(this.context, 0);
    x.set(chunk, VAD_CONTEXT);
    const out = await this.session.run({
      input: this.makeInput(x),
      state: this.state,
      sr: this.sr,
    });
    const [probName, stateName] = this.session.outputNames;
    this.state = out[stateName];
    this.context = x.slice(x.length - VAD_CONTEXT);
    return Number(out[probName].data[0]);
  }
}

/**
 * How many chunks one burst may hold: the server drops what is longer. A multiple of five, where a
 * chunk of this detector and a frame of the server's wake word end together (2,560 samples).
 */
export const BURST_CHUNKS = Math.floor((wake_listen.burst_s * RATE) / VAD_CHUNK / 5) * 5;

/** Whether the server can have heard the wake word: speech went to it a moment ago (`at`, in ms). */
export function wakeExpected(at: number | null, now: number): boolean {
  return at !== null && now - at < wake_listen.after_burst_s * 1000;
}

export type GateEvent =
  | { type: "burst_start" }
  | { type: "audio"; samples: Int16Array<ArrayBuffer> }
  | { type: "burst_end" };

/**
 * Local VAD-gated burst emitter: buffers `preRollS` before speech onset and holds open for
 * `hangoverS` after speech falls below `negThresh`. Speech longer than the server takes in one
 * burst goes on in the next. Silence never leaves the device.
 */
export class VadBurstGate {
  private readonly preRollChunks: number;
  private readonly hangoverChunks: number;
  private preRoll: Int16Array<ArrayBuffer>[] = [];
  private active = false;
  private silentChunks = 0;
  private sent = 0; // chunks of this burst

  constructor(private readonly params: VadConfig = speech_burst) {
    this.preRollChunks = Math.max(1, Math.ceil((params.pre_roll_s * RATE) / VAD_CHUNK));
    this.hangoverChunks = Math.max(1, Math.ceil((params.hangover_s * RATE) / VAD_CHUNK));
  }

  reset(): void {
    this.preRoll = [];
    this.active = false;
    this.silentChunks = 0;
  }

  feed(chunk: Int16Array<ArrayBuffer>, prob: number): GateEvent[] {
    const events: GateEvent[] = [];
    if (!this.active) {
      this.preRoll.push(chunk);
      while (this.preRoll.length > this.preRollChunks) this.preRoll.shift();
      if (prob >= this.params.thresh) {
        this.active = true;
        this.silentChunks = 0;
        events.push({ type: "burst_start" });
        this.sent = this.preRoll.length;
        for (const buffered of this.preRoll) {
          events.push({ type: "audio", samples: buffered });
        }
        this.preRoll = [];
      }
      return events;
    }

    if (this.sent === BURST_CHUNKS) {
      events.push({ type: "burst_end" }, { type: "burst_start" });
      this.sent = 0;
    }
    events.push({ type: "audio", samples: chunk });
    this.sent += 1;
    if (prob >= this.params.neg_thresh) {
      this.silentChunks = 0;
    } else {
      this.silentChunks += 1;
      if (this.silentChunks >= this.hangoverChunks) {
        this.active = false;
        this.silentChunks = 0;
        events.push({ type: "burst_end" });
      }
    }
    return events;
  }
}
