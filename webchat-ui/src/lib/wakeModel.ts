/** Minimal ONNX Runtime session interface used by Silero VAD. */
export interface Tensor {
  data: ArrayLike<number | bigint>;
}
export interface Session {
  readonly outputNames: readonly string[];
  run(feeds: Record<string, Tensor>): Promise<Record<string, Tensor>>;
}

export const RATE = 16_000;
export const VAD_CHUNK = 512; // 32 ms at 16 kHz
export const VAD_CONTEXT = 64;

export interface VadParams {
  thresh: number;
  negThresh: number;
  preRollS: number;
  hangoverS: number;
}

export const DEFAULT_VAD_PARAMS: VadParams = {
  thresh: 0.25,
  negThresh: 0.125,
  preRollS: 0.8,
  hangoverS: 1.0,
};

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

export type GateEvent =
  | { type: "burst_start" }
  | { type: "audio"; samples: Int16Array<ArrayBuffer> }
  | { type: "burst_end" };

/**
 * Local VAD-gated burst emitter: buffers `preRollS` before speech onset and holds open for
 * `hangoverS` after speech falls below `negThresh`. Silence never leaves the device.
 */
export class VadBurstGate {
  private readonly preRollChunks: number;
  private readonly hangoverChunks: number;
  private preRoll: Int16Array<ArrayBuffer>[] = [];
  private active = false;
  private silentChunks = 0;

  constructor(private readonly params: VadParams = DEFAULT_VAD_PARAMS) {
    this.preRollChunks = Math.max(1, Math.ceil((params.preRollS * RATE) / VAD_CHUNK));
    this.hangoverChunks = Math.max(1, Math.ceil((params.hangoverS * RATE) / VAD_CHUNK));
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
        for (const buffered of this.preRoll) {
          events.push({ type: "audio", samples: buffered });
        }
        this.preRoll = [];
      }
      return events;
    }

    events.push({ type: "audio", samples: chunk });
    if (prob >= this.params.negThresh) {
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
