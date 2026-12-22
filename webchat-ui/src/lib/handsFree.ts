import type { Heard } from "@/lib/listenSocket";

type Piece = Int16Array<ArrayBuffer>;

/** Unified local-VAD + server-side wake-listen/STT session. */
export interface WakeListenSession {
  feed(piece: Piece): void;
  cancel(): void;
  reset(): void;
  close(): void;
}

/** What hands-free listening is made of, so its rules can be tested without a browser. */
export interface Parts {
  session(callbacks: {
    onWake: () => void;
    onWords: (words: string) => void;
    onFinal: (heard: Heard) => void;
    onCancelled: () => void;
    onLost: (why?: string) => void;
    onFail: () => void;
    onShare: (share: number) => void;
  }): Promise<WakeListenSession>;
  microphone(onSound: (piece: Piece) => void, onLost: () => void): Promise<{ stop(): Promise<void> }>;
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
  /** A request being said was lost: `why` in the server's words, none when the connection failed. */
  lost(why?: string): void;
}

/**
 * Listens for the wake word (VAD-gated locally, matched server-side) and then streams the spoken
 * request on the same socket, again and again until stopped.
 */
export class HandsFree {
  private session: WakeListenSession | null = null;
  private mic: { stop(): Promise<void> } | null = null;
  private hearing = false;
  private held = false;
  private stopped = false;

  constructor(private readonly parts: Parts, private readonly told: Told) {}

  async start(): Promise<void> {
    this.told.state({ kind: "loading", share: 0 });
    try {
      const mic = await this.parts.microphone(
        (piece) => this.hear(piece),
        () => this.fail("The microphone was disconnected."),
      );
      if (this.stopped) return void (await mic.stop());
      this.mic = mic;
    } catch (error) {
      const refused = error instanceof Error && error.name === "NotAllowedError";
      this.fail(
        refused
          ? "Allow microphone access in your browser to listen for the wake word."
          : error instanceof MicrophoneError
            ? error.message
            : "Jarvis couldn’t open your microphone.",
      );
      return;
    }
    try {
      const session = await this.parts.session({
        onWake: () => this.onWake(),
        onWords: (words) => {
          if (this.hearing && !this.stopped) this.told.state({ kind: "hearing", words });
        },
        onFinal: (heard) => this.onFinal(heard),
        onCancelled: () => {
          if (this.stopped) return;
          this.hearing = false;
          this.listen();
        },
        onLost: (why) => {
          if (this.stopped) return;
          this.hearing = false;
          this.told.lost(why);
          this.listen();
        },
        onFail: () => this.fail("Listening for the wake word stopped working. Turn it on again."),
        onShare: (share) => this.mic && this.told.state({ kind: "loading", share }),
      });
      if (this.stopped) return session.close();
      this.session = session;
      this.listen();
    } catch {
      this.fail("Jarvis couldn’t load the wake word. Check your connection and try again.");
    }
  }

  /** Stop for good: the microphone closes and a request being said is dropped. */
  stop(): void {
    if (this.stopped) return;
    this.stopped = true;
    this.hearing = false;
    this.told.state({ kind: "off" });
    this.release();
  }

  /** Drop the request being said and listen for the wake word again. */
  cancel(): void {
    if (!this.hearing) return;
    this.hearing = false;
    this.session?.cancel();
    this.listen();
  }

  /** Ignore the wake word while the person dictates with the microphone button. */
  hold(held: boolean): void {
    if (this.held === held) return;
    this.held = held;
    if (held) this.cancel();
    if (!this.hearing) this.listen();
  }

  private listen(): void {
    if (this.stopped || !this.session) return;
    this.session.reset();
    this.told.state(this.held ? { kind: "held" } : { kind: "listening" });
  }

  private hear(piece: Piece): void {
    if (this.session && (!this.held || this.hearing)) {
      this.session.feed(piece);
    }
  }

  private onWake(): void {
    if (this.stopped || this.held || this.hearing) return;
    this.hearing = true;
    this.told.state({ kind: "hearing", words: "" });
    this.told.woken();
  }

  private onFinal(heard: Heard): void {
    if (this.stopped) return;
    this.hearing = false;
    this.listen();
    if (heard.text) this.told.asked(heard);
  }

  private fail(error: string): void {
    if (this.stopped) return;
    this.stopped = true;
    this.hearing = false;
    this.told.state({ kind: "failed", error });
    this.release();
  }

  private release(): void {
    this.session?.close();
    void this.mic?.stop();
  }
}

/** A microphone that can't be listened to, in words for the person. */
export class MicrophoneError extends Error {}
