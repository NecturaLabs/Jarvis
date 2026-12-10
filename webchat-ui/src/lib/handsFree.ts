import type { Heard } from "@/lib/listenSocket";

type Piece = Int16Array<ArrayBuffer>;

/** Finds the wake word in the sound it is given, on the device. */
export interface Detector {
  feed(piece: Piece): void;
  /** Forget what was heard; the next sample fed is sample 0. */
  reset(): void;
  close(): void;
}

/** What hands-free listening is made of, so its rules can be tested without a browser. */
export interface Parts {
  /** `onWake` is told how many samples since the last reset the wake word ended at. */
  detector(onWake: (at: number) => void, onFail: () => void, onShare: (share: number) => void): Promise<Detector>;
  microphone(onSound: (piece: Piece) => void, onLost: () => void): Promise<{ stop(): Promise<void> }>;
  request(onWords: (words: string) => void): { send(piece: Piece): void; done: Promise<Heard | null>; close(): void };
}

export type HandsFreeState =
  | { kind: "off" }
  | { kind: "loading"; share: number }
  | { kind: "listening" }
  | { kind: "held" } // while the person dictates with the microphone button
  | { kind: "hearing"; words: string }
  | { kind: "failed"; error: string };

export interface Told {
  state(state: HandsFreeState): void;
  woken(): void;
  asked(heard: Heard): void;
  /** The connection failed while a request was being said. */
  lost(): void;
}

const RECENT = 16000; // samples kept while the detector works through them

/**
 * Listens for the wake word and then for one request, again and again until stopped.
 *
 * Until the wake word is heard, sound goes to the detector and nowhere else. From its end on, sound
 * goes to one request; when the person stops talking, its words are handed over and the next wake
 * word is waited for.
 */
export class HandsFree {
  private detector: Detector | null = null;
  private mic: { stop(): Promise<void> } | null = null;
  private request: ReturnType<Parts["request"]> | null = null;
  private recent: { end: number; piece: Piece }[] = [];
  private fed = 0;
  private held = false;
  private cancelled = false;
  private stopped = false;

  constructor(private readonly parts: Parts, private readonly told: Told) {}

  async start(): Promise<void> {
    this.told.state({ kind: "loading", share: 0 });
    try {
      // The microphone first: what it needs from the person is asked before anything is fetched.
      const mic = await this.parts.microphone((piece) => this.hear(piece), () => this.fail("The microphone was disconnected."));
      if (this.stopped) return void (await mic.stop());
      this.mic = mic;
    } catch (error) {
      const refused = error instanceof Error && error.name === "NotAllowedError";
      this.fail(refused
        ? "Allow microphone access in your browser to listen for the wake word."
        : error instanceof MicrophoneError ? error.message : "Jarvis couldn’t open your microphone.");
      return;
    }
    try {
      const detector = await this.parts.detector(
        (at) => void this.wake(at),
        () => this.fail("Listening for the wake word stopped working. Turn it on again."),
        (share) => this.mic && this.told.state({ kind: "loading", share }),
      );
      if (this.stopped) return detector.close();
      this.detector = detector;
      this.listen();
    } catch {
      this.fail("Jarvis couldn’t load the wake word. Check your connection and try again.");
    }
  }

  /** Stop for good: the microphone closes and a request being said is dropped. */
  stop(): void {
    if (this.stopped) return;
    this.stopped = true;
    this.told.state({ kind: "off" });
    this.release();
  }

  /** Drop the request being said and listen for the wake word again. */
  cancel(): void {
    this.cancelled = true;
    this.request?.close();
  }

  /** Ignore the wake word while the person dictates. */
  hold(held: boolean): void {
    if (this.held === held) return;
    this.held = held;
    if (held) this.cancel();
    if (!this.request) this.listen();
  }

  private listen(): void {
    if (this.stopped || !this.detector) return;
    this.detector.reset();
    this.recent = [];
    this.fed = 0;
    this.told.state(this.held ? { kind: "held" } : { kind: "listening" });
  }

  private hear(piece: Piece): void {
    if (this.request) this.request.send(piece);
    else if (this.detector && !this.held) {
      this.fed += piece.length;
      this.recent.push({ end: this.fed, piece });
      while (this.recent[0].end < this.fed - RECENT) this.recent.shift();
      this.detector.feed(piece);
    }
  }

  private async wake(at: number): Promise<void> {
    if (this.stopped || this.held || this.request) return;
    const request = this.parts.request((words) => {
      if (this.request === request && !this.stopped) this.told.state({ kind: "hearing", words });
    });
    this.request = request;
    this.cancelled = false;
    // The detector is a little behind the microphone: what was said since belongs to the request.
    for (const { end, piece } of this.recent) {
      if (end > at) request.send(piece.slice(Math.max(0, piece.length - (end - at))));
    }
    this.told.state({ kind: "hearing", words: "" });
    this.told.woken();
    const heard = await request.done;
    if (this.stopped) return;
    this.request = null;
    this.listen();
    if (this.cancelled) return;
    if (!heard) this.told.lost();
    else if (heard.text) this.told.asked(heard);
  }

  private fail(error: string): void {
    if (this.stopped) return;
    this.stopped = true;
    this.told.state({ kind: "failed", error });
    this.release();
  }

  private release(): void {
    this.request?.close();
    this.detector?.close();
    void this.mic?.stop();
  }
}

/** A microphone that can't be listened to, in words for the person. */
export class MicrophoneError extends Error {}
