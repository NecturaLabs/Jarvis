/**
 * Gapless Web Audio player for streamed base64 sentence chunks (WAV or Ogg Opus, `playsOpus`).
 *
 * Every player plays through one AudioContext for the page: `prime()` during a user gesture
 * (e.g. submitting a message) unlocks it, and it stays unlocked for replies that start without
 * one, such as a queued message sent when the reply before it ends.
 */

let sharedContext: AudioContext | null = null;

/** 20 ms of silence as Ogg Opus: decoding it tells whether this browser plays speech as Opus. */
const OPUS_PROBE = "T2dnUwACAAAAAAAAAAAuZ5AcAAAAAOOvOAABE09wdXNIZWFkAQE4AYC7AAAAAABPZ2dTAAAAAAAAAAAAAC5nkBwBAAAAhbF2dQEuT3B1c1RhZ3MGAAAAZmZtcGVnAQAAABQAAABlbmNvZGVyPUxhdmMgbGlib3B1c09nZ1MABPgEAAAAAAAALmeQHAIAAABGynSsAg8ReAvkwTbsxY2MSUaZpCaweAfJcifhROpV8fDA1d3pUmA=";
const OPUS_PROBE_MS = 2000;
let opusProbe: Promise<boolean> | null = null;

/**
 * Whether this browser plays Ogg Opus both ways the page plays reply speech: decoded with Web Audio
 * for the sentences as they stream, and in a media element for a kept reply. Asked once per page.
 * The server then sends speech as Opus, about a twentieth of the WAV it sends otherwise (Safari
 * before 18.4 plays no Ogg).
 */
export function playsOpus(): Promise<boolean> {
  opusProbe ??= probeOpus();
  return opusProbe;
}

/** `playsOpus` asked anew. */
export async function probeOpus(): Promise<boolean> {
  try {
    if (typeof Audio === "undefined" || typeof OfflineAudioContext === "undefined") return false;
    if (!new Audio().canPlayType('audio/ogg; codecs="opus"')) return false;
    const bytes = Uint8Array.from(window.atob(OPUS_PROBE), (c) => c.charCodeAt(0));
    const decoded = new OfflineAudioContext(1, 4800, 48000).decodeAudioData(bytes.buffer);
    const late = new Promise<null>((resolve) => setTimeout(() => resolve(null), OPUS_PROBE_MS));
    const buffer = await Promise.race([decoded, late]);
    return buffer !== null && buffer.length > 0;
  } catch {
    return false;
  }
}

function audioContext(): AudioContext | null {
  if (typeof AudioContext === "undefined") return null;
  if (!sharedContext || sharedContext.state === "closed") sharedContext = new AudioContext();
  return sharedContext;
}

let floor: Promise<boolean> = Promise.resolve(true);

/**
 * Give the person the floor: no speech starts until they give it back, so the microphone hears
 * them and not Jarvis. What was ready to be spoken meanwhile then starts, or is dropped when they
 * `asked` something.
 */
export function takeFloor(): (asked: boolean) => void {
  let settle: (speak: boolean) => void = () => {};
  const held = new Promise<boolean>((resolve) => {
    settle = resolve;
  });
  floor = held;
  return (asked) => {
    if (floor === held) floor = Promise.resolve(true);
    settle(!asked);
  };
}

/** Whether speech that is ready now may start: settles once nobody is talking to the page. */
export function maySpeak(): Promise<boolean> {
  return floor;
}

const throughPage = new WeakSet<HTMLAudioElement>();

/**
 * Have `audio` play through the page's audio context. Firefox takes what a context plays out of
 * the microphone, and leaves in what a media element plays by itself.
 */
export function playThroughPage(audio: HTMLAudioElement): void {
  const ctx = audioContext();
  if (!ctx || throughPage.has(audio)) return;
  throughPage.add(audio);
  if (ctx.state === "suspended") void ctx.resume().catch(() => {});
  ctx.createMediaElementSource(audio).connect(ctx.destination);
}

export class StreamAudioPlayer {
  private nextTime = 0;
  private active = new Set<AudioBufferSourceNode>();
  private chain: Promise<void>;
  private stopped = false;
  private streamDone = false;
  private hasStarted = false;
  private onPlayingChange?: (playing: boolean) => void;
  private before: StreamAudioPlayer | null;
  private resolveFinished!: () => void;
  /** Settles once this reply has been heard to its end, or was stopped. */
  readonly finished: Promise<void>;

  /**
   * `before` is a reply still being heard: this one starts when it ends, and stopping this one
   * stops it too.
   */
  constructor(onPlayingChange?: (playing: boolean) => void, before: StreamAudioPlayer | null = null) {
    this.onPlayingChange = onPlayingChange;
    this.before = before;
    this.finished = new Promise<void>((resolve) => {
      this.resolveFinished = resolve;
    });
    this.chain = before ? before.finished : Promise.resolve();
    // Once heard, the reply before is let go, so a run of queued replies is not all kept.
    void before?.finished.then(() => {
      if (this.before === before) this.before = null;
    });
  }

  get isStopped(): boolean {
    return this.stopped;
  }

  /** Whether this reply's audio is being heard now. */
  get isPlaying(): boolean {
    return this.hasStarted && !this.stopped;
  }

  prime(): void {
    if (this.stopped) return;
    const ctx = audioContext();
    if (ctx && ctx.state === "suspended") {
      void ctx.resume().catch(() => {
        // Autoplay policy may still block if not in a gesture
      });
    }
  }

  enqueueBase64(b64: string): void {
    if (this.stopped || !b64) return;
    const raw = window.atob(b64);
    const bytes = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) {
      bytes[i] = raw.charCodeAt(i);
    }
    const wanted = maySpeak(); // what comes while the person talks is dropped when they asked something
    this.chain = this.chain.then(() => this.schedule(bytes.buffer, wanted)).catch(() => {
      // Skip malformed chunk without breaking the rest of the stream
    });
  }

  markStreamDone(): void {
    this.streamDone = true;
    this.chain = this.chain.then(() => {
      if (!this.stopped && this.active.size === 0) {
        if (this.hasStarted) {
          this.hasStarted = false;
          this.onPlayingChange?.(false);
        }
        this.resolveFinished();
      }
    });
  }

  /** Stop this reply's audio and, unless `withBefore` is false, the reply it waits for. */
  stop(withBefore = true): void {
    if (withBefore) this.before?.stop();
    this.before = null;
    if (this.stopped) return;
    this.stopped = true;
    for (const src of this.active) {
      try {
        src.onended = null;
        src.stop();
        src.disconnect();
      } catch {
        // Already stopped
      }
    }
    this.active.clear();
    if (this.hasStarted) {
      this.hasStarted = false;
      this.onPlayingChange?.(false);
    }
    this.resolveFinished();
  }

  /** Stop what is being heard, of this reply or the one before it; what has not begun stays to be spoken. */
  hush(): void {
    if (this.isPlaying) this.stop();
    else this.before?.hush();
  }

  private async schedule(arrayBuffer: ArrayBuffer, wanted: Promise<boolean>): Promise<void> {
    if (this.stopped) return;
    const ctx = audioContext();
    if (!ctx) return;
    if (ctx.state === "suspended") {
      try {
        await ctx.resume();
      } catch {
        return;
      }
    }
    if (this.stopped) return;
    const buffer = await ctx.decodeAudioData(arrayBuffer.slice(0));
    if (!(await wanted) || !(await maySpeak())) this.stop(false);
    if (this.stopped) return;
    const source = ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(ctx.destination);
    const startAt = Math.max(ctx.currentTime + 0.01, this.nextTime);
    source.onended = () => {
      this.active.delete(source);
      source.disconnect();
      if (!this.stopped && this.streamDone && this.active.size === 0) {
        this.hasStarted = false;
        this.onPlayingChange?.(false);
        this.resolveFinished();
      }
    };
    source.start(startAt);
    // Counted only once it plays: a sentence that fails to start must not hold `finished` back.
    this.nextTime = startAt + buffer.duration;
    this.active.add(source);
    if (!this.hasStarted) {
      this.hasStarted = true;
      this.onPlayingChange?.(true);
    }
  }
}
