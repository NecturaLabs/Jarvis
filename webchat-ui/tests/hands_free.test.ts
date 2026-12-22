import { expect, test } from "bun:test";
import { HandsFree, MicrophoneError, type HandsFreeState } from "../src/lib/handsFree";
import { PLAYBACK } from "../src/lib/micStream";
import { onFirstTouch } from "../src/lib/useHandsFree";
import type { Heard } from "../src/lib/listenSocket";
import { SileroVadStream, VAD_CHUNK, VadBurstGate, type Session } from "../src/lib/wakeModel";

type Piece = Int16Array<ArrayBuffer>;
const piece = (value: number, length = 100): Piece => new Int16Array(length).fill(value);

/** Hands-free listening over parts that do only what a test says. */
function rig({ mic = null as Error | null, session = null as Error | null } = {}) {
  const log = {
    states: [] as HandsFreeState[],
    woken: 0,
    lost: 0,
    why: undefined as string | undefined,
    asked: [] as Heard[],
    fed: [] as Piece[],
    resets: 0,
    cancels: 0,
    closed: [] as string[],
  };
  let sound: (piece: Piece) => void = () => {};
  let lost = () => {};
  let cb = {
    onWake: () => {},
    onWords: (_words: string) => {},
    onFinal: (_heard: Heard) => {},
    onCancelled: () => {},
    onLost: (_why?: string) => {},
    onFail: () => {},
  };
  const listening = new HandsFree(
    {
      microphone: async (onSound, onLost) => {
        if (mic) throw mic;
        [sound, lost] = [onSound, onLost];
        return { stop: async () => void log.closed.push("mic") };
      },
      session: async (callbacks) => {
        callbacks.onShare(0.5);
        if (session) throw session;
        cb = callbacks;
        return {
          feed: (p) => void log.fed.push(p),
          cancel: () => void log.cancels++,
          reset: () => void log.resets++,
          close: () => void log.closed.push("session"),
        };
      },
    },
    {
      state: (state) => void log.states.push(state),
      woken: () => void log.woken++,
      asked: (heard) => void log.asked.push(heard),
      lost: (why) => {
        log.lost++;
        log.why = why;
      },
    },
  );
  return {
    listening,
    log,
    say: (p: Piece) => sound(p),
    lose: () => lost(),
    wake: () => cb.onWake(),
    words: (w: string) => cb.onWords(w),
    finish: (h: Heard) => cb.onFinal(h),
    lostTurn: (why?: string) => cb.onLost(why),
  };
}
const last = (states: HandsFreeState[]) => states.at(-1);

test("sound feeds the VAD-gated wake session and loads cleanly", async () => {
  const { listening, log, say } = rig();
  await listening.start();
  say(piece(1));
  expect(log.fed).toEqual([piece(1)]);
  expect(log.states).toEqual([
    { kind: "loading", share: 0 },
    { kind: "loading", share: 0.5 },
    { kind: "listening" },
  ]);
});

test("server wake transitions to hearing, emits partial words and final request", async () => {
  const { listening, log, say, wake, words, finish } = rig();
  await listening.start();
  say(piece(1));
  wake();
  expect(log.woken).toBe(1);
  expect(last(log.states)).toEqual({ kind: "hearing", words: "" });
  words("play");
  expect(last(log.states)).toEqual({ kind: "hearing", words: "play" });
  finish({ text: "play jazz", clip: "c" });
  expect(log.asked).toEqual([{ text: "play jazz", clip: "c" }]);
  expect(last(log.states)).toEqual({ kind: "listening" });
  expect(log.resets).toBe(2);
  say(piece(5));
  expect(log.fed.at(-1)).toEqual(piece(5));
});

test("an empty final or a cancel asks nothing and returns to listening", async () => {
  const { listening, log, wake, finish } = rig();
  await listening.start();
  wake();
  finish({ text: "", clip: "" });
  wake();
  listening.cancel();
  expect(log.cancels).toBe(1);
  expect(log.asked).toEqual([]);
  expect(last(log.states)).toEqual({ kind: "listening" });
});

test("while held nothing is fed to the wake session", async () => {
  const { listening, log, say, wake } = rig();
  await listening.start();
  listening.hold(true);
  expect(last(log.states)).toEqual({ kind: "held" });
  say(piece(1));
  wake();
  expect(log.fed).toEqual([]);
  expect(log.woken).toBe(0);
  listening.hold(false);
  say(piece(2));
  expect(log.fed).toEqual([piece(2)]);
});

test("turned off, it closes the microphone and session and ignores late finals", async () => {
  const { listening, log, wake, finish } = rig();
  await listening.start();
  wake();
  listening.stop();
  finish({ text: "too late", clip: "c" });
  expect(log.closed).toEqual(["session", "mic"]);
  expect(log.asked).toEqual([]);
  expect(last(log.states)).toEqual({ kind: "off" });
});

test("turned off while it is still starting, nothing is left open", async () => {
  const { listening, log } = rig();
  const started = listening.start();
  listening.stop();
  await started;
  expect(log.closed).toEqual(["mic"]);
});

const refused = Object.assign(new Error("no"), { name: "NotAllowedError" });
for (const [what, parts, words] of [
  ["a refused microphone", { mic: refused }, "Allow microphone access"],
  ["the computer's own sound", { mic: new MicrophoneError("Monitor of Speakers") }, "Monitor of Speakers"],
  ["no microphone", { mic: new Error("none") }, "couldn’t open your microphone"],
  ["a wake session that can't open", { session: new Error("404") }, "couldn’t load the wake word"],
] as const) {
  test(`${what} is said and nothing is left open`, async () => {
    const { listening, log } = rig(parts);
    await listening.start();
    const state = last(log.states);
    expect(state?.kind === "failed" && state.error).toContain(words);
    expect(log.closed).toEqual("session" in parts ? ["mic"] : []);
  });
}

test("an unplugged microphone ends it", async () => {
  const { listening, log, lose } = rig();
  await listening.start();
  lose();
  expect(last(log.states)?.kind).toBe("failed");
  expect(log.closed).toEqual(["session", "mic"]);
});

test("a lost dictation reports lost and returns to listening", async () => {
  const { listening, log, wake, lostTurn } = rig();
  await listening.start();
  wake();
  lostTurn();
  expect(log.lost).toBe(1);
  expect(last(log.states)).toEqual({ kind: "listening" });
});

test("a lost dictation passes on why the server says it was lost", async () => {
  const { listening, log, wake, lostTurn } = rig();
  await listening.start();
  wake();
  lostTurn("Speech is unavailable.");
  expect(log.why).toBe("Speech is unavailable.");
});

test("SileroVadStream maintains context and recurrent state across chunks", async () => {
  const seenStates: number[] = [];
  const session: Session = {
    outputNames: ["output", "stateN"],
    run: async ({ input, state }) => {
      seenStates.push(Number(state.data[0]));
      return {
        output: { data: [Number(input.data[input.data.length - 1])] },
        stateN: { data: [Number(state.data[0]) + 1] },
      };
    },
  };
  const vad = new SileroVadStream(
    session,
    (data) => ({ data }),
    (data) => ({ data }),
    { data: [16_000n] },
  );
  expect(await vad.probability(new Float32Array(VAD_CHUNK).fill(0.4))).toBeCloseTo(0.4);
  expect(await vad.probability(new Float32Array(VAD_CHUNK).fill(0.1))).toBeCloseTo(0.1);
  vad.reset();
  await vad.probability(new Float32Array(VAD_CHUNK));
  expect(seenStates).toEqual([0, 1, 0]);
});

test("VadBurstGate drops silence and flushes pre-roll + hangover bursts", () => {
  const gate = new VadBurstGate({ thresh: 0.25, neg_thresh: 0.125, pre_roll_s: 0.064, hangover_s: 0.064 });
  const c1 = piece(1, VAD_CHUNK);
  const c2 = piece(2, VAD_CHUNK);
  const c3 = piece(3, VAD_CHUNK);
  const c4 = piece(4, VAD_CHUNK);
  const c5 = piece(5, VAD_CHUNK);
  expect(gate.feed(c1, 0.05)).toEqual([]);
  const onset = gate.feed(c2, 0.4);
  expect(onset.map((e) => e.type)).toEqual(["burst_start", "audio", "audio"]);
  expect(gate.feed(c3, 0.2).map((e) => e.type)).toEqual(["audio"]); // above neg_thresh
  expect(gate.feed(c4, 0.05).map((e) => e.type)).toEqual(["audio"]); // hangover 1
  expect(gate.feed(c5, 0.05).map((e) => e.type)).toEqual(["audio", "burst_end"]); // hangover 2 -> end
});

test("an input that carries what the computer plays is not a microphone", () => {
  for (const name of [
    "Monitor of Built-in Audio",
    "Stereo Mix (Realtek)",
    "BlackHole 2ch",
    "CABLE Output (VB-Audio Virtual Cable)",
  ]) {
    expect(PLAYBACK.test(name)).toBe(true);
  }
  for (const name of ["", "Built-in Microphone", "Webcam with a Monitor Mount", "Headset (Hands-Free)"]) {
    expect(PLAYBACK.test(name)).toBe(false);
  }
});

test("a page starts listening at its first touch only, and not once that is over", () => {
  const page = new EventTarget();
  let started = 0;
  onFirstTouch(page, () => void started++, new AbortController().signal);
  for (const touch of ["pointerdown", "keydown", "pointerdown"]) page.dispatchEvent(new Event(touch));
  expect(started).toBe(1);
  const over = new AbortController();
  onFirstTouch(page, () => void started++, over.signal);
  over.abort();
  page.dispatchEvent(new Event("keydown"));
  expect(started).toBe(1);
});
