import { afterAll, describe, expect, test } from "bun:test";

class FakeSource {
  buffer: unknown = null;
  onended: (() => void) | null = null;
  constructor(private readonly started: FakeSource[]) {}
  connect(): void {}
  disconnect(): void {}
  start(): void {
    this.started.push(this);
  }
  stop(): void {}
  /** The browser finishing this sentence. */
  end(): void {
    this.onended?.();
  }
}

const contexts: FakeContext[] = [];

class FakeContext {
  state = "running";
  currentTime = 0;
  destination = {};
  started: FakeSource[] = [];
  constructor() {
    contexts.push(this);
  }
  async resume(): Promise<void> {}
  async close(): Promise<void> {}
  async decodeAudioData(): Promise<{ duration: number }> {
    return { duration: 1 };
  }
  createBufferSource(): FakeSource {
    return new FakeSource(this.started);
  }
}

const global = globalThis as { AudioContext?: unknown; window?: unknown };
const original = global.AudioContext;
global.AudioContext = FakeContext;
global.window ??= globalThis; // the player decodes sentences with `window.atob`
const { StreamAudioPlayer, probeOpus } = await import("../src/lib/streamAudio");

afterAll(() => {
  global.AudioContext = original;
});

const sentence = btoa("RIFF fake wav");
const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

describe("replies heard one after another", () => {
  test("every player plays through the page's one audio context", async () => {
    const first = new StreamAudioPlayer();
    const second = new StreamAudioPlayer();
    first.enqueueBase64(sentence);
    second.enqueueBase64(sentence);
    await settle();
    expect(contexts.length).toBe(1);
    first.stop();
    second.stop();
  });

  test("a queued message's reply starts only once the reply before it was heard", async () => {
    const started = contexts[0].started;
    const before = started.length;
    const first = new StreamAudioPlayer();
    first.enqueueBase64(sentence);
    await settle();
    const next = new StreamAudioPlayer(undefined, first);
    next.enqueueBase64(sentence);
    next.markStreamDone();
    await settle();
    expect(started.length).toBe(before + 1); // only the first reply plays
    first.enqueueBase64(sentence); // its speech still streams in after "done"
    first.markStreamDone();
    await settle();
    expect(started.length).toBe(before + 2);
    expect(next.isPlaying).toBe(false);
    started[before].end();
    started[before + 1].end();
    await first.finished;
    await settle();
    expect(started.length).toBe(before + 3);
    expect(next.isPlaying).toBe(true);
    next.stop();
  });

  test("stopping a waiting reply stops the one being heard as well", async () => {
    const first = new StreamAudioPlayer();
    first.enqueueBase64(sentence);
    await settle();
    const next = new StreamAudioPlayer(undefined, first);
    next.stop();
    expect(first.isStopped).toBe(true);
    expect(next.isStopped).toBe(true);
    await first.finished;
    await next.finished;
  });

  test("a stopped player takes no more sentences", async () => {
    const started = contexts[0].started;
    const player = new StreamAudioPlayer();
    player.stop();
    const before = started.length;
    player.enqueueBase64(sentence);
    await settle();
    expect(started.length).toBe(before);
  });
});

describe("the format speech is asked in", () => {
  const g = globalThis as { Audio?: unknown; OfflineAudioContext?: unknown };

  function browser(canPlay: string, decode: () => Promise<{ length: number }>): void {
    g.Audio = class {
      canPlayType(): string {
        return canPlay;
      }
    };
    g.OfflineAudioContext = class {
      decodeAudioData = decode;
    };
  }

  afterAll(() => {
    delete g.Audio;
    delete g.OfflineAudioContext;
  });

  test("a browser that plays and decodes Ogg Opus is sent Opus", async () => {
    browser("probably", async () => ({ length: 960 }));
    expect(await probeOpus()).toBe(true);
  });

  test("one that cannot play it, or cannot decode it, is sent WAV", async () => {
    browser("", async () => ({ length: 960 }));
    expect(await probeOpus()).toBe(false);
    browser("maybe", () => Promise.reject(new Error("EncodingError")));
    expect(await probeOpus()).toBe(false);
    delete g.OfflineAudioContext;
    expect(await probeOpus()).toBe(false);
  });
});
