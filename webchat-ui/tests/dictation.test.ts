import { expect, test } from "bun:test";
import { dictatedText, editedText } from "../src/lib/dictation";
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
