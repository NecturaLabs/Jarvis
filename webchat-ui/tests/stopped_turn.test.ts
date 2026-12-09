import { describe, expect, test } from "bun:test";
import { endingOf } from "../src/lib/stoppedTurn";

describe("what the page does with a reply that did not finish", () => {
  test("a stopped turn the server saved stays, with its chat", () => {
    expect(endingOf({ stopped: true, saved: true, acted: false })).toBe("keep-saved");
    expect(endingOf({ stopped: true, saved: true, acted: true })).toBe("keep-saved");
  });

  test("a stop before any output gives the words back, whatever the page saw", () => {
    expect(endingOf({ stopped: true, saved: false, acted: false })).toBe("restore");
    expect(endingOf({ stopped: true, saved: false, acted: true })).toBe("restore");
  });

  test("a reply that failed after steps keeps its activity; one that failed at once gives the words back", () => {
    expect(endingOf({ stopped: false, saved: false, acted: true })).toBe("keep");
    expect(endingOf({ stopped: false, saved: false, acted: false })).toBe("restore");
  });
});
