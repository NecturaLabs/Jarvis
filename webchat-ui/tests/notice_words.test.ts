import { describe, expect, test } from "bun:test";
import {
  STEER_QUEUED,
  composerSend,
  removedNotice,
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
    expect(STEER_QUEUED).toBe("Jarvis is already writing its answer. Your message goes next.");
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
