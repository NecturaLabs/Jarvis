import { describe, expect, test } from "bun:test";
import { editOutcome, focusAfter, leftAlone, leftLine, queueAnnouncement, startedLine } from "../src/lib/queueEdit";

const item = (id: string, text: string) => ({ id, text });
const a = item("a", "First");
const b = item("b", "Second");
const c = item("c", "Third");

describe("editing a queued message in its row", () => {
  test("Enter saves changed words and keeps the row", () => {
    expect(editOutcome("enter", "Second, fixed", "Second")).toBe("save");
  });

  test("Enter on words nobody changed saves nothing", () => {
    expect(editOutcome("enter", "  Second ", "Second")).toBe("cancel");
  });

  test("Enter on an empty field stays in the field: Remove is the way to drop a message", () => {
    expect(editOutcome("enter", "   ", "Second")).toBe("stay");
  });

  test("Esc cancels whatever was typed", () => {
    expect(editOutcome("escape", "Something else", "Second")).toBe("cancel");
  });

  test("leaving the field saves what was typed, and reverts an empty or unchanged field", () => {
    expect(editOutcome("blur", "Second, fixed", "Second")).toBe("save");
    expect(editOutcome("blur", "", "Second")).toBe("cancel");
    expect(editOutcome("blur", "Second", "Second")).toBe("cancel");
  });
});

describe("where focus goes after a row leaves the queue", () => {
  test("to the same button of the next row", () => {
    expect(focusAfter(["a", "b", "c"], "a")).toEqual({ id: "b" });
    expect(focusAfter(["a", "b", "c"], "b")).toEqual({ id: "c" });
  });

  test("else to the previous row", () => {
    expect(focusAfter(["a", "b", "c"], "c")).toEqual({ id: "b" });
  });

  test("else to the composer", () => {
    expect(focusAfter(["a"], "a")).toBe("composer");
    expect(focusAfter(["a"], "missing")).toBe("composer");
  });
});

describe("what the queue says to a screen reader", () => {
  test("a new message is named, clipped, with the count", () => {
    expect(queueAnnouncement([a], [a, b], "")).toBe("Queued: Second. 2 waiting.");
    const long = item("l", "word ".repeat(30));
    const said = queueAnnouncement([], [long], "");
    expect(said.startsWith("Queued: word word")).toBe(true);
    expect(said).toContain("…");
    expect(said.endsWith("1 waiting.")).toBe(true);
    expect(said.length).toBeLessThan(90);
  });

  test("words that end a sentence themselves get no second full stop", () => {
    const done = item("d", "Reply with exactly the word GAMMA.");
    expect(queueAnnouncement([], [done], "")).toBe("Queued: Reply with exactly the word GAMMA. 1 waiting.");
    expect(startedLine("Why?", 0)).toBe("Sending: Why? Nothing is waiting.");
  });

  test("a removed message says removed, a sent one says sent", () => {
    expect(queueAnnouncement([a, b], [a], "remove")).toBe("Removed. 1 waiting.");
    expect(queueAnnouncement([a, b], [b], "send")).toBe("Sent now. 1 waiting.");
    expect(queueAnnouncement([a], [], "remove")).toBe("Removed. Nothing is waiting.");
  });

  test("a message that left by itself or in another tab is said so", () => {
    expect(queueAnnouncement([a, b], [b], "")).toBe("A waiting message was sent or removed. 1 waiting.");
  });

  test("a message the server started as a run says so, with the words and the count", () => {
    expect(startedLine("First", 1)).toBe("Sending: First. 1 waiting.");
    expect(startedLine("First", 0)).toBe("Sending: First. Nothing is waiting.");
    const long = startedLine("word ".repeat(30), 2);
    expect(long).toContain("…");
    expect(long.length).toBeLessThan(100);
  });

  test("the front message that left by itself is found, so the words can wait for the run that shows why", () => {
    expect(leftAlone([a, b], [b], "")).toBe(a);
    expect(leftAlone([a], [], "")).toBe(a);
    expect(leftLine(1)).toBe("A waiting message was sent or removed. 1 waiting.");
  });

  test("a message we removed or sent, a later one that left, or a swap for a new one is not 'started'", () => {
    expect(leftAlone([a, b], [b], "remove")).toBeUndefined();
    expect(leftAlone([a, b], [b], "send")).toBeUndefined();
    expect(leftAlone([a, b], [a], "")).toBeUndefined();
    expect(leftAlone([a, b], [b, c], "")).toBeUndefined();
    expect(leftAlone([a, b], [a, b], "")).toBeUndefined();
    expect(leftAlone([], [a], "")).toBeUndefined();
  });

  test("a steer the reply could not take moves the row to the front: said as moved, not as queued", () => {
    expect(queueAnnouncement([a, b, c], [c, a, b], "send")).toBe("Moved to next. 3 waiting.");
    // Without the send, a reorder is not said (another tab's doing).
    expect(queueAnnouncement([a, b, c], [c, a, b], "")).toBe("");
  });

  test("an edit names its place", () => {
    expect(queueAnnouncement([a, b], [a, item("b", "Second, fixed")], "edit")).toBe("Message 2 edited.");
  });

  test("nothing changed, nothing said", () => {
    expect(queueAnnouncement([a, b], [a, b], "")).toBe("");
    expect(queueAnnouncement([a, b, c], [c, b, a], "")).toBe("");
  });
});
