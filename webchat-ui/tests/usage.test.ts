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
      "320.0k of 1.00M tokens",
    );
    expect(amountWords({ used: 320_000, limit: null, resets: null }, "tokens")).toBe(
      "320.0k tokens, no limit",
    );
    expect(byteWords(2_000_000_000)).toBe("2.00 GB");
    expect(byteWords(512)).toBe("512 B");
  });

  test("a window that has not started has no reset to show", () => {
    expect(resetWords(null, 100)).toBe("");
    expect(resetWords(50, 100)).toBe("");
    expect(resetWords(100 + 3600, 100)).toContain("in 1 h");
    const at = new Date(2026, 0, 5, 3, 5).getTime() / 1000;
    expect(resetWords(at, at - 60)).toBe("Resets 3:05 AM, in 1 min");
    expect(resetWords(at, at - 60, "24h")).toBe("Resets 03:05, in 1 min");
  });
});
