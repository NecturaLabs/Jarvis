import { expect, test } from "bun:test";
import { formatReplyTiming } from "../src/lib/replyTiming";

test("reports compact minutes and seconds with a TPS label", () => {
  expect(formatReplyTiming(130.34, 91.2)).toBe("Done in 2m 10.34s · 91.2\u00a0TPS");
  expect(formatReplyTiming(260)).toBe("Done in 4m 20s");
  expect(formatReplyTiming(61)).toBe("Done in 1m 01s");
  expect(formatReplyTiming(59.999)).toBe("Done in 1m 00s");
  expect(formatReplyTiming(0)).toBe("Done in 0s");
});

test("omits unavailable timing or rate instead of displaying a misleading value", () => {
  expect(formatReplyTiming(2.4, Number.POSITIVE_INFINITY)).toBe("Done in 2.4s");
  expect(formatReplyTiming(2.4, 0)).toBe("Done in 2.4s");
  expect(formatReplyTiming(-2, 90)).toBe("");
  expect(formatReplyTiming(Number.NaN, 90)).toBe("");
  expect(formatReplyTiming(undefined, 90)).toBe("");
});
