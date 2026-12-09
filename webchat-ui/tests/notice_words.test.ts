import { describe, expect, test } from "bun:test";
import {
  CONNECTION_LOST,
  NO_CONNECTION_QUEUE,
  NO_CONNECTION_WORDS,
  STEER_QUEUED,
  STOP_FAILED,
  composerSend,
  handoffNext,
  removedNotice,
  stopTakesLine,
  stoppedNotice,
} from "../src/lib/noticeWords";

describe("what the notice line says after a stop", () => {
  test("a stop that starts the chat's next message says so", () => {
    expect(stoppedNotice({ restored: false, next: "same" })).toBe("Stopped. Sending your next message.");
  });

  test("a stop that lets another chat's message start names that chat", () => {
    expect(stoppedNotice({ restored: false, next: { title: "Site rebuild" } })).toBe(
      "Stopped. Jarvis is now working in Site rebuild.",
    );
    expect(stoppedNotice({ restored: false, next: { title: " " } })).toBe("Stopped. Jarvis is now working in another chat.");
  });

  test("a stop before any output says the message is back in the box", () => {
    expect(stoppedNotice({ restored: true, next: "none" })).toBe(
      "Stopped before Jarvis wrote anything. Your message is back in the box.",
    );
    expect(stoppedNotice({ restored: true, next: "same" })).toBe(
      "Stopped before Jarvis wrote anything. Your message is back in the box. Sending your next message.",
    );
  });

  test("a plain stop with nothing next says nothing: the conversation shows Stopped", () => {
    expect(stoppedNotice({ restored: false, next: "none" })).toBe("");
  });
});

describe("the other notice words", () => {
  test("a steer the reply could not take explains where it went", () => {
    expect(STEER_QUEUED).toBe("Jarvis is finishing its reply. Your message goes next.");
  });

  test("a removed message is quoted, clipped", () => {
    expect(removedNotice("Also add tests")).toBe("Removed: Also add tests");
    expect(removedNotice("x".repeat(100)).length).toBeLessThan(60);
  });
});

describe("the composer's send words", () => {
  test("it sends when this chat is the one that works or nothing runs", () => {
    expect(composerSend(undefined)).toEqual({ label: "Send", aria: "Send message", hint: "send", queues: false });
  });

  test("it queues while Jarvis works in another chat", () => {
    expect(composerSend("Site rebuild")).toEqual({
      label: "Queue",
      aria: "Queue message for after Jarvis finishes in Site rebuild",
      hint: "queue",
      queues: true,
    });
    expect(composerSend("").aria).toBe("Queue message for after Jarvis finishes in the other chat");
  });
});

describe("which run a stop handed over to", () => {
  const base = { ended: "x", open: "y", title: "Site rebuild" };

  test("another chat's run is named", () => {
    expect(handoffNext({ ...base, run: "z" })).toEqual({ title: "Site rebuild" });
  });

  test("the open chat's own run is not 'another' chat: its message is simply sent next", () => {
    expect(handoffNext({ ...base, run: "y" })).toBe("same");
  });

  test("no run, or the stopped chat's own, is no handoff", () => {
    expect(handoffNext({ ...base, run: undefined })).toBeNull();
    expect(handoffNext({ ...base, run: "x" })).toBeNull();
  });

  test("a stop from a page with no chat of its own still names another chat's run", () => {
    expect(handoffNext({ run: "z", ended: "", open: undefined, title: "T" })).toEqual({ title: "T" });
  });
});

describe("what a failed action says when the browser could not reach the server", () => {
  test("a stop that did not arrive says the reply still runs and what to press", () => {
    expect(STOP_FAILED).toBe("Could not stop the reply. It is still running: press Stop again.");
  });

  test("words that did not leave the page say they are still there", () => {
    expect(NO_CONNECTION_WORDS).toBe("No connection. Your message is still in the box.");
    expect(NO_CONNECTION_QUEUE).toBe("No connection. Your waiting messages are unchanged.");
  });

  test("a reply the connection cut off says so, not that Jarvis is in maintenance", () => {
    expect(CONNECTION_LOST).toBe("The connection to Jarvis was lost. Try again.");
  });
});

describe("a stop with nothing to say", () => {
  test("clears an earlier stop's words", () => {
    expect(stopTakesLine("Stopped. Sending your next message.", "")).toBe(true);
  });

  test("leaves another notice, such as a removed message's Undo, where it is", () => {
    expect(stopTakesLine("Removed: Also add tests", "")).toBe(false);
    expect(stopTakesLine(undefined, "")).toBe(false);
  });

  test("a stop with words always takes the line", () => {
    expect(stopTakesLine("Removed: Also add tests", "Stopped. Sending your next message.")).toBe(true);
  });
});
