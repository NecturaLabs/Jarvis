import { expect, test } from "bun:test";
import { Dictation, dictatedText, editedText, type DictationEnd } from "../src/lib/dictation";
import type { Heard } from "../src/lib/listenSocket";
import { Resampler, joined, writeWav } from "../src/lib/sound";

const start = { before: "", skip: 0 };

test("heard words go after what was typed and may still change", () => {
  const draft = { before: "Dear Ann, ", skip: 0 };
  expect(dictatedText(draft, "")).toBe("Dear Ann, ");
  expect(dictatedText(draft, "I right")).toBe("Dear Ann, I right");
  expect(dictatedText(draft, "I write to you")).toBe("Dear Ann, I write to you");
  expect(dictatedText(start, " hello there ")).toBe("hello there");
});

test("an edit is kept and only later words are added", () => {
  const edited = editedText("Play Jazz!", "play jars");
  expect(dictatedText(edited, "play jars")).toBe("Play Jazz!");
  expect(dictatedText(edited, "play jazz and dim the lights")).toBe("Play Jazz! and dim the lights");
});

test("words deleted while dictating do not come back", () => {
  expect(dictatedText(editedText("", "no wait"), "no wait play jazz")).toBe("play jazz");
});

/** A tone's strength after resampling it in microphone-sized pieces. */
function strength(rate: number, tone: number): number {
  const resampler = new Resampler(rate);
  const out: Int16Array[] = [];
  for (let at = 0; at < rate; at += 2048) {
    out.push(resampler.feed(Float32Array.from({ length: Math.min(2048, rate - at) }, (_, i) =>
      Math.sin((2 * Math.PI * tone * (at + i)) / rate))));
  }
  const sound = joined(out).slice(500, -500);
  return Math.sqrt(sound.reduce((sum, v) => sum + v * v, 0) / sound.length) / (0x7fff / Math.SQRT2);
}

for (const rate of [8000, 16000, 44100, 48000, 96000]) {
  test(`a ${rate} Hz microphone keeps speech`, () => {
    expect(strength(rate, 1000)).toBeCloseTo(1, 1);
    expect(strength(rate, 3000)).toBeCloseTo(1, 1);
  });
}

test("sound 16 kHz can't carry is removed, not folded into speech", () => {
  expect(strength(48000, 10000)).toBeLessThan(0.01);
  expect(strength(44100, 12000)).toBeLessThan(0.01);
});

test("a second of sound is a second long, whatever the pieces", () => {
  const resampler = new Resampler(44100);
  let length = 0;
  for (let i = 0; i < 100; i++) length += resampler.feed(new Float32Array(441)).length;
  expect(length).toBeGreaterThan(15900);
  expect(length).toBeLessThanOrEqual(16000);
});

test("the recording sent whole is a 16 kHz mono WAV", async () => {
  const view = new DataView(await writeWav(Int16Array.of(1, -2)).arrayBuffer());
  expect(view.byteLength).toBe(48);
  expect(view.getUint32(24, true)).toBe(16000);
  expect(view.getInt16(46, true)).toBe(-2);
});

/** A dictation over parts that do only what a test says. */
async function rig(before = "", whole: () => Promise<Heard | null> = async () => null) {
  const log = { box: before, states: [] as string[], ends: [] as DictationEnd<string>[], uploads: 0, finishes: 0 };
  let words: (text: string) => void = () => {};
  let settle: (heard: Heard | null) => void = () => {};
  const dictation = new Dictation<string>(
    {
      microphone: async () => ({ stop: async () => {} }),
      live: (onWords) => {
        words = (text) => onWords(text);
        return {
          send: () => {},
          close: () => settle(null),
          finish: () => {
            log.finishes++;
            return new Promise((resolve) => (settle = resolve));
          },
        };
      },
      whole: () => {
        log.uploads++;
        return whole();
      },
      box: () => log.box,
    },
    {
      state: (state) => void log.states.push(state),
      text: (text) => void (log.box = text),
      over: (end) => void log.ends.push(end),
    },
  );
  await dictation.open();
  const pause = () => new Promise((resolve) => setTimeout(resolve));
  return { dictation, log, hear: (text: string) => words(text), end: async (heard: Heard | null) => (await pause(), settle(heard), await pause()) };
}

test("a message sent twice while its last words come is sent once, with all of them", async () => {
  const { dictation, log, hear, end } = await rig();
  hear("play");
  dictation.send("now");
  dictation.send("now");
  await end({ text: "play jazz", clip: "c" });
  expect(log.box).toBe("play jazz");
  expect(log.ends).toEqual([{ clip: "c", send: "now" }]);
  expect(log.finishes).toBe(1);
});

test("sending after the microphone was pressed again waits for the last words too", async () => {
  const { dictation, log, end } = await rig();
  void dictation.finish();
  dictation.send("now");
  await end({ text: "play jazz", clip: "c" });
  expect(log.ends).toEqual([{ clip: "c", send: "now" }]);
});

test("an edit made while the last words come is kept", async () => {
  const { dictation, log, hear, end } = await rig();
  hear("play jars");
  void dictation.finish();
  dictation.edit("Play jazz");
  await end({ text: "play jars loudly", clip: "c" });
  expect(log.box).toBe("Play jazz loudly");
});

test("a draft sent after saying nothing is sent as it is", async () => {
  const { dictation, log, end } = await rig("Dear Ann");
  dictation.send("now");
  await end({ text: "", clip: "" });
  expect(log.ends).toEqual([{ clip: "", send: "now" }]);
});

test("saying nothing is an error when nothing is to be sent", async () => {
  for (const send of [false, true]) {
    const { dictation, log, end } = await rig(send ? "" : "Dear Ann");
    if (send) dictation.send("now");
    else void dictation.finish();
    await end({ text: "", clip: "" });
    expect(log.ends[0].error).toBeInstanceOf(Error);
    expect(log.ends[0].send).toBeUndefined();
  }
});

test("a broken connection has the recording uploaded, and nothing is sent when that fails", async () => {
  const good = await rig("", async () => ({ text: "play jazz", clip: "c" }));
  good.dictation.send("now");
  await good.end(null);
  expect(good.log.ends).toEqual([{ clip: "c", send: "now" }]);
  const signedOut = await rig();
  signedOut.dictation.send("now");
  await signedOut.end(null);
  expect(signedOut.log.ends).toEqual([{}]);
  const failure = new Error("no");
  const failed = await rig("", async () => { throw failure; });
  failed.dictation.send("now");
  await failed.end(null);
  expect(failed.log.ends).toEqual([{ error: failure }]);
  expect(good.log.uploads + failed.log.uploads + signedOut.log.uploads).toBe(3);
  expect(good.log.states).toEqual(["opening", "recording", "finishing"]);
});
