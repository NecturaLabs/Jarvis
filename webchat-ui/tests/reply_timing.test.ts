import { expect, test } from "bun:test";
import { formatReplyTiming, thoughtTiming } from "../src/lib/replyTiming";

test("reports compact minutes and seconds with a TPS label", () => {
  expect(formatReplyTiming(130.34, 91.2)).toBe("Done in 2m 10.34s · 91.2\u00a0TPS");
  expect(formatReplyTiming(260)).toBe("Done in 4m 20s");
  expect(formatReplyTiming(61)).toBe("Done in 1m 1s");
  expect(formatReplyTiming(59.999)).toBe("Done in 1m");
  expect(formatReplyTiming(0)).toBe("Done in 0s");
});

test("reads in the reply's language", () => {
  expect(formatReplyTiming(2.4, 91.2, "he")).toBe("הושלם תוך 2.4 שניות · 91.2\u00a0TPS");
  expect(formatReplyTiming(260, undefined, "de")).toBe("Fertig in 4 Min., 20 Sek.");
});

test("omits unavailable timing or rate instead of displaying a misleading value", () => {
  expect(formatReplyTiming(2.4, Number.POSITIVE_INFINITY)).toBe("Done in 2.4s");
  expect(formatReplyTiming(2.4, 0)).toBe("Done in 2.4s");
  expect(formatReplyTiming(-2, 90)).toBe("");
  expect(formatReplyTiming(Number.NaN, 90)).toBe("");
  expect(formatReplyTiming(undefined, 90)).toBe("");
});

test("thinking time combines all thought steps before formatting hours", () => {
  const step = { action: "thought", label: "Thinking", status: "done" } as const;
  expect(thoughtTiming([
    { ...step, step_id: 1, seconds: 3500 },
    { ...step, step_id: 2, seconds: 223 },
  ], "en")).toBe("Thought for 1h 2m 3s");
});
