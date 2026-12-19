import { describe, expect, test } from "bun:test";
import { tickDelay } from "../src/lib/tick";

describe("how often a running clock redraws", () => {
  test("every second while it shows seconds", () => {
    for (const age of [0, 1, 3, 30, 59.9]) expect(tickDelay(age)).toBe(1000);
  });

  test("every 15 seconds once it shows minutes", () => {
    for (const age of [60, 61, 600, 7200]) expect(tickDelay(age)).toBe(15000);
  });

  test("a clock that has not started or is not a number ticks like a new one", () => {
    expect(tickDelay(-5)).toBe(1000);
    expect(tickDelay(Number.NaN)).toBe(1000);
  });
});
