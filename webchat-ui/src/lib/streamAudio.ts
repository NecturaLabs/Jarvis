/**
 * Gapless Web Audio player for streamed base64 WAV sentence chunks.
 *
 * Call `prime()` during a user gesture (e.g. submitting a message) so the
 * AudioContext is unlocked before the first audio chunk arrives over NDJSON.
 */
export class StreamAudioPlayer {
  private ctx: AudioContext | null = null;
  private nextTime = 0;
  private active = new Set<AudioBufferSourceNode>();
  private chain: Promise<void> = Promise.resolve();
  private stopped = false;
  private streamDone = false;
  private hasStarted = false;
  private onPlayingChange?: (playing: boolean) => void;

  constructor(onPlayingChange?: (playing: boolean) => void) {
    this.onPlayingChange = onPlayingChange;
  }

  prime(): void {
    if (this.stopped || typeof AudioContext === "undefined") return;
    if (!this.ctx) {
      this.ctx = new AudioContext();
    }
    if (this.ctx.state === "suspended") {
      void this.ctx.resume().catch(() => {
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
    this.chain = this.chain.then(() => this.schedule(bytes.buffer)).catch(() => {
      // Skip malformed chunk without breaking the rest of the stream
    });
  }

  markStreamDone(): void {
    this.streamDone = true;
    this.chain = this.chain.then(() => {
      if (!this.stopped && this.active.size === 0) {
        this.onPlayingChange?.(false);
      }
    });
  }

  stop(): void {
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
    if (this.ctx) {
      const toClose = this.ctx;
      this.ctx = null;
      void toClose.close().catch(() => {});
    }
    if (this.hasStarted) {
      this.hasStarted = false;
      this.onPlayingChange?.(false);
    }
  }

  private async schedule(arrayBuffer: ArrayBuffer): Promise<void> {
    if (this.stopped || typeof AudioContext === "undefined") return;
    if (!this.ctx) {
      this.ctx = new AudioContext();
    }
    if (this.ctx.state === "suspended") {
      try {
        await this.ctx.resume();
      } catch {
        return;
      }
    }
    if (this.stopped || !this.ctx) return;
    const buffer = await this.ctx.decodeAudioData(arrayBuffer.slice(0));
    if (this.stopped || !this.ctx) return;
    const source = this.ctx.createBufferSource();
    source.buffer = buffer;
    source.connect(this.ctx.destination);
    const startAt = Math.max(this.ctx.currentTime + 0.01, this.nextTime);
    this.nextTime = startAt + buffer.duration;
    this.active.add(source);
    if (!this.hasStarted) {
      this.hasStarted = true;
      this.onPlayingChange?.(true);
    }
    source.onended = () => {
      this.active.delete(source);
      if (!this.stopped && this.streamDone && this.active.size === 0) {
        this.hasStarted = false;
        this.onPlayingChange?.(false);
      }
    };
    source.start(startAt);
  }
}
