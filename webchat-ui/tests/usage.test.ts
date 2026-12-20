import { describe, expect, test } from "bun:test";
import { amountWords, byteWords, resetWords, share, waitWords } from "../src/lib/usage";

describe("usage bars", () => {
  test("a wait reads as the server words it", () => {
    expect(waitWords(30)).toBe("1 min");
    expect(waitWords(72 * 60)).toBe("1 h 12 min");
    expect(waitWords(3 * 86400 + 4 * 3600)).toBe("3 d 4 h");
  });

  test("a bar is as full as its use, and empty with no limit", () => {
    expect(share({ used: 250, limit: 1000, resets: null })).toBe(0.25);
    expect(share({ used: 5000, limit: 1000, resets: null })).toBe(1);
    expect(share({ used: 5000, limit: null, resets: null })).toBe(0);
  });

  test("amounts read in tokens or bytes", () => {
    expect(amountWords({ used: 320_000, limit: 1_000_000, resets: null }, "tokens")).toBe(
      "320K of 1M tokens",
    );
    expect(amountWords({ used: 320_000, limit: null, resets: null }, "tokens")).toBe(
      "320K tokens, no limit",
    );
    expect(byteWords(2_000_000_000)).toBe("2.0 GB");
    expect(byteWords(512)).toBe("512 B");
  });

  test("a window that has not started has no reset to show", () => {
    expect(resetWords(null, 100)).toBe("");
    expect(resetWords(50, 100)).toBe("");
    expect(resetWords(100 + 3600, 100)).toContain("in 1 h");
  });
});

test("usage warnings use unrounded percentages and distinguish unlimited accounts", async () => {
  const { usageTone } = await import("../src/lib/usage");
  const reading = (used: number, limit: number | null = 100) => ({used, limit, resets: null});
  expect(usageTone(reading(79.99))).toBe("normal");
  expect(usageTone(reading(80))).toBe("warning");
  expect(usageTone(reading(99.99))).toBe("warning");
  expect(usageTone(reading(100))).toBe("exhausted");
  expect(usageTone(reading(102))).toBe("exhausted");
  expect(usageTone(reading(110, null))).toBe("normal");
});
