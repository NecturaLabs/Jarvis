import { describe, expect, test } from "bun:test";
import { refusedSteer, restoresAfterFailedFollow } from "../src/lib/queueView";

describe("a followed reply that failed before it made anything", () => {
  const held = { items: [{ id: "q1", text: "Broken." }], held: true };

  test("its words come back to the box when no queue holds them", () => {
    expect(restoresAfterFailedFollow("Typed in another tab.", { items: [], held: false })).toBe(true);
  });

  test("a message the queue started is first in the paused queue again: the box stays as it is", () => {
    expect(restoresAfterFailedFollow("Broken.", held)).toBe(false);
  });

  test("no words, nothing to bring back", () => {
    expect(restoresAfterFailedFollow("  ", { items: [], held: false })).toBe(false);
  });
});

describe("a steer the server found no run for", () => {
  test("is sent as a new message once the page's own run is over", () => {
    expect(refusedSteer({ stillRunning: false })).toBe("send");
  });

  test("goes back to the box while the page still waits for its run to end, so it never steers again", () => {
    expect(refusedSteer({ stillRunning: true })).toBe("restore");
  });
});
