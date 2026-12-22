import { expect, test } from "bun:test";
import { keepUnits } from "../src/lib/utils";

test("a number stays on its unit's line, and the rest of the sentence may break", () => {
  const seen = (text: string) => keepUnits(text).replaceAll("\u00a0", "_");
  expect(seen("Resets Fri at 7:43 AM, in 1 h 59 min")).toBe("Resets Fri at 7:43_AM, in 1_h_59_min");
  expect(seen("7.4M of 12M tokens · Resets at 09:31, in 3 d 3 h")).toBe("7.4M of 12M tokens · Resets at 09:31, in 3_d_3_h");
  expect(seen("0 B of 2.0 GB")).toBe("0_B of 2.0_GB");
  expect(seen("Dec 24, 2026")).toBe("Dec 24, 2026");
});
