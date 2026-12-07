import { expect, test } from "bun:test";
import { formatReplyTiming } from "../src/lib/replyTiming";

test("reports minutes and hundredths of seconds with a TPS label", () => {
  expect(formatReplyTiming(130.34, 91.2)).toBe("Finished in 2 mins and 10.34 seconds · 91.2\u00a0TPS");
  expect(formatReplyTiming(61)).toBe("Finished in 1 min and 1 second");
  expect(formatReplyTiming(59.999)).toBe("Finished in 1 min");
  expect(formatReplyTiming(0)).toBe("Finished in 0 seconds");
});

test("omits unavailable timing or rate instead of displaying a misleading value", () => {
  expect(formatReplyTiming(2.4, Number.POSITIVE_INFINITY)).toBe("Finished in 2.4 seconds");
  expect(formatReplyTiming(2.4, 0)).toBe("Finished in 2.4 seconds");
  expect(formatReplyTiming(-2, 90)).toBe("");
  expect(formatReplyTiming(Number.NaN, 90)).toBe("");
  expect(formatReplyTiming(undefined, 90)).toBe("");
});
