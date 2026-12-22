import { audio } from "@contracts/limits.json";
/** Sound at 16 kHz, as speech recognition takes it. */
export const RATE = audio.rate_hz;

const CROSSINGS = 16; // the filter's length: more is sharper
const PASSBAND = 0.92; // of what fits under half the lower rate, leaving the filter room to fall

const gcd = (a: number, b: number): number => (b ? gcd(b, a % b) : a);

/**
 * Turns a microphone's samples into 16 kHz 16-bit ones, piece by piece.
 *
 * Browsers open a microphone at its own rate, and not all of them can connect one to a 16 kHz
 * `AudioContext`. A windowed-sinc filter keeps what 16 kHz cannot carry from folding back as noise.
 */
export class Resampler {
  private readonly step: number;
  private readonly phases: number;
  private readonly half: number;
  private readonly kernels: Float32Array[] = [];
  private held: Float32Array<ArrayBufferLike>;
  private at = 0; // the next output's place after `held[half - 1]`, in 1/phases of a sample

  constructor(rate: number) {
    const shared = gcd(rate, RATE);
    this.step = rate / shared;
    this.phases = RATE / shared;
    const ratio = Math.max(1, rate / RATE);
    this.half = Math.ceil(CROSSINGS * ratio);
    this.held = new Float32Array(this.half - 1);
    const cutoff = PASSBAND / ratio;
    for (let phase = 0; phase < this.phases; phase++) {
      const kernel = new Float32Array(this.half * 2);
      let sum = 0;
      for (let i = 0; i < kernel.length; i++) {
        const x = i - (this.half - 1) - phase / this.phases;
        const sinc = x === 0 ? cutoff : Math.sin(Math.PI * cutoff * x) / (Math.PI * x);
        kernel[i] = sinc * (0.5 + 0.5 * Math.cos((Math.PI * x) / this.half));
        sum += kernel[i];
      }
      this.kernels.push(kernel.map((value) => value / sum));
    }
  }

  feed(piece: Float32Array): Int16Array<ArrayBuffer> {
    const sound = new Float32Array(this.held.length + piece.length);
    sound.set(this.held);
    sound.set(piece, this.held.length);
    const out: number[] = [];
    for (;;) {
      const first = Math.floor(this.at / this.phases);
      if (first + this.half * 2 > sound.length) break;
      const kernel = this.kernels[this.at % this.phases];
      let value = 0;
      for (let i = 0; i < kernel.length; i++) value += kernel[i] * sound[first + i];
      out.push(Math.max(-1, Math.min(1, value)) * 0x7fff);
      this.at += this.step;
    }
    const used = Math.min(Math.floor(this.at / this.phases), sound.length);
    this.held = sound.slice(used);
    this.at -= used * this.phases;
    return Int16Array.from(out);
  }
}

/** The pieces as one recording. */
export function joined(pieces: Int16Array[]): Int16Array<ArrayBuffer> {
  const whole = new Int16Array(pieces.reduce((sum, piece) => sum + piece.length, 0));
  let at = 0;
  for (const piece of pieces) {
    whole.set(piece, at);
    at += piece.length;
  }
  return whole;
}
/** 16 kHz samples as a WAV file. */
export function writeWav(samples: Int16Array): Blob {
  const view = new DataView(new ArrayBuffer(44 + samples.length * 2));
  const word = (at: number, value: string) => {
    for (let i = 0; i < 4; i++) view.setUint8(at + i, value.charCodeAt(i));
  };
  word(0, "RIFF");
  view.setUint32(4, 36 + samples.length * 2, true);
  word(8, "WAVE");
  word(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, RATE, true);
  view.setUint32(28, RATE * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  word(36, "data");
  view.setUint32(40, samples.length * 2, true);
  samples.forEach((value, i) => view.setInt16(44 + i * 2, value, true));
  return new Blob([view], { type: "audio/wav" });
}
