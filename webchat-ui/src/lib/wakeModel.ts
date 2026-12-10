/** What a wake word model is run with: the part of ONNX Runtime's session used here. */
export interface Tensor {
  data: ArrayLike<number | bigint>;
}
export interface Session {
  readonly outputNames: readonly string[];
  run(feeds: Record<string, Tensor>): Promise<Record<string, Tensor>>;
}

export const STEP = 1280; // 80 ms at 16 kHz, one step of the model
const WARMUP_STEPS = 25; // 2 s of silence: the state every stream starts from, as in training

/**
 * One wake word model over a stream of sound, as `livekit.wakeword` runs it: each step takes 80 ms
 * and the state the last one left, and gives a score.
 */
export class WakeStream {
  private state: Record<string, Tensor> = {};

  private constructor(
    private readonly session: Session,
    private readonly sound: (samples: Float32Array) => Tensor,
    private warm: Record<string, Tensor>,
  ) {}

  /** `zeros` is the state before any sound, by input name. */
  static async open(
    session: Session,
    zeros: Record<string, Tensor>,
    sound: (samples: Float32Array) => Tensor,
  ): Promise<WakeStream> {
    const stream = new WakeStream(session, sound, zeros);
    stream.reset();
    for (let i = 0; i < WARMUP_STEPS; i++) await stream.step(new Float32Array(STEP));
    stream.warm = stream.state;
    return stream;
  }

  /** Forget all sound heard so far. */
  reset(): void {
    this.state = this.warm;
  }

  /** The score of the wake word ending in these 80 ms. */
  async step(samples: Float32Array): Promise<number> {
    const out = await this.session.run({ chunk: this.sound(samples), ...this.state });
    const [score, ...states] = this.session.outputNames;
    this.state = Object.fromEntries(states.map((name) => [name.replace(/_out$/, ""), out[name]]));
    return Number(out[score].data[0]);
  }
}
