import { expect, test } from "bun:test";
import { HandsFree, MicrophoneError, type HandsFreeState } from "../src/lib/handsFree";
import { PLAYBACK } from "../src/lib/micStream";
import { onFirstTouch } from "../src/lib/useHandsFree";
import type { Heard } from "../src/lib/listenSocket";
import { STEP, WakeStream, type Session } from "../src/lib/wakeModel";

type Piece = Int16Array<ArrayBuffer>;
const settle = () => new Promise((resolve) => setTimeout(resolve));
const piece = (value: number, length = 100): Piece => new Int16Array(length).fill(value);

/** Hands-free listening over parts that do only what a test says. */
function rig({ mic = null as Error | null, detector = null as Error | null } = {}) {
  const log = { states: [] as HandsFreeState[], woken: 0, lost: 0, asked: [] as Heard[], fed: [] as Piece[], resets: 0, closed: [] as string[] };
  const requests: { sent: Piece[]; words: (text: string) => void; end: (heard: Heard | null) => void }[] = [];
  let sound: (piece: Piece) => void = () => {};
  let lost = () => {};
  let wake: (at: number) => void = () => {};
  const listening = new HandsFree(
    {
      microphone: async (onSound, onLost) => {
        if (mic) throw mic;
        [sound, lost] = [onSound, onLost];
        return { stop: async () => void log.closed.push("mic") };
      },
      detector: async (onWake, _onFail, onShare) => {
        onShare(0.5);
        if (detector) throw detector;
        wake = onWake;
        return {
          feed: (p) => void log.fed.push(p),
          reset: () => void log.resets++,
          close: () => void log.closed.push("detector"),
        };
      },
      request: (onWords) => {
        let end: (heard: Heard | null) => void = () => {};
        const done = new Promise<Heard | null>((resolve) => (end = resolve));
        const sent: Piece[] = [];
        requests.push({ sent, words: onWords, end });
        return { send: (p) => void sent.push(p), done, close: () => end(null) };
      },
    },
    {
      state: (state) => void log.states.push(state),
      woken: () => void log.woken++,
      asked: (heard) => void log.asked.push(heard),
      lost: () => void log.lost++,
    },
  );
  return { listening, log, requests, say: (p: Piece) => sound(p), lose: () => lost(), wake: (at: number) => wake(at) };
}
const last = (states: HandsFreeState[]) => states.at(-1);

test("before the wake word sound goes to the detector and nowhere else", async () => {
  const { listening, log, requests, say } = rig();
  await listening.start();
  say(piece(1));
  expect(log.fed).toEqual([piece(1)]);
  expect(requests).toEqual([]);
  expect(log.states).toEqual([{ kind: "loading", share: 0 }, { kind: "loading", share: 0.5 }, { kind: "listening" }]);
});

test("a request is what was said from the wake word's end on, and nothing before it", async () => {
  const { listening, log, requests, say, wake } = rig();
  await listening.start();
  say(piece(1));
  say(piece(2));
  say(piece(3));
  wake(150); // half of the second piece: the detector was behind
  say(piece(4));
  expect(requests[0].sent).toEqual([piece(2, 50), piece(3), piece(4)]);
  expect(log.woken).toBe(1);
  requests[0].words("play");
  expect(last(log.states)).toEqual({ kind: "hearing", words: "play" });
  requests[0].end({ text: "play jazz", clip: "c" });
  await settle();
  expect(log.asked).toEqual([{ text: "play jazz", clip: "c" }]);
  expect(last(log.states)).toEqual({ kind: "listening" });
  expect(log.resets).toBe(2);
  say(piece(5));
  expect(log.fed.at(-1)).toEqual(piece(5));
});

test("a wake word with nothing after it, a cancel or a failed connection asks nothing", async () => {
  const { listening, log, requests, wake } = rig();
  await listening.start();
  wake(0);
  requests[0].end({ text: "", clip: "" });
  await settle();
  wake(0);
  listening.cancel();
  await settle();
  expect(requests.length).toBe(2);
  expect(log.asked).toEqual([]);
  expect(last(log.states)).toEqual({ kind: "listening" });
});

test("while the person dictates nothing is listened to", async () => {
  const { listening, log, requests, say, wake } = rig();
  await listening.start();
  listening.hold(true);
  expect(last(log.states)).toEqual({ kind: "held" });
  say(piece(1));
  wake(10);
  expect(log.fed).toEqual([]);
  expect(requests).toEqual([]);
  listening.hold(false);
  say(piece(2));
  expect(log.fed).toEqual([piece(2)]);
});

test("turned off, it closes the microphone and drops the request being said", async () => {
  const { listening, log, requests, wake } = rig();
  await listening.start();
  wake(0);
  listening.stop();
  requests[0].end({ text: "too late", clip: "c" });
  await settle();
  expect(log.closed).toEqual(["detector", "mic"]);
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
  ["a wake word that can't be fetched", { detector: new Error("404") }, "couldn’t load the wake word"],
] as const) {
  test(`${what} is said and nothing is left open`, async () => {
    const { listening, log } = rig(parts);
    await listening.start();
    const state = last(log.states);
    expect(state?.kind === "failed" && state.error).toContain(words);
    expect(log.closed).toEqual("detector" in parts ? ["mic"] : []);
  });
}

test("an unplugged microphone ends it", async () => {
  const { listening, log, lose } = rig();
  await listening.start();
  lose();
  expect(last(log.states)?.kind).toBe("failed");
  expect(log.closed).toEqual(["detector", "mic"]);
});

test("a wake word model starts from warm silence and carries its state from step to step", async () => {
  const seen: number[] = [];
  const session: Session = {
    outputNames: ["score", "count_out"],
    run: async ({ chunk, count }) => {
      seen.push(Number(count.data[0]));
      return { score: { data: [chunk.data[0]] }, count_out: { data: [Number(count.data[0]) + 1] } };
    },
  };
  const stream = await WakeStream.open(session, { count: { data: [0] } }, (data) => ({ data }));
  expect(seen.at(-1)).toBe(24);
  expect(await stream.step(new Float32Array(STEP).fill(0.5))).toBe(0.5);
  await stream.step(new Float32Array(STEP));
  stream.reset();
  await stream.step(new Float32Array(STEP));
  expect(seen.slice(-3)).toEqual([25, 26, 25]);
});

test("a request whose connection failed is said to be lost, a cancelled one is not", async () => {
  const { listening, log, requests, wake } = rig();
  await listening.start();
  wake(0);
  listening.cancel();
  await settle();
  expect(log.lost).toBe(0);
  wake(0);
  requests[1].end(null);
  await settle();
  expect(log.lost).toBe(1);
  expect(last(log.states)).toEqual({ kind: "listening" });
});

test("an input that carries what the computer plays is not a microphone", () => {
  for (const name of ["Monitor of Built-in Audio", "Stereo Mix (Realtek)", "BlackHole 2ch", "CABLE Output (VB-Audio Virtual Cable)"]) {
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
