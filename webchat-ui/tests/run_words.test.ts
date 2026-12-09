import { describe, expect, test } from "bun:test";
import {
  contextFigure,
  elapsedWords,
  otherRunLine,
  queueHeading,
  queueLine,
  tabTitle,
  waitingLine,
} from "../src/lib/runWords";

describe("how long a run has worked", () => {
  test("seconds, minutes and hours, in the words a person would say", () => {
    expect(elapsedWords(0)).toBe("0 s");
    expect(elapsedWords(35)).toBe("35 s");
    expect(elapsedWords(60)).toBe("1 min");
    expect(elapsedWords(42 * 60 + 20)).toBe("42 min");
    expect(elapsedWords(3600)).toBe("1 h");
    expect(elapsedWords(3600 + 5 * 60)).toBe("1 h 5 min");
    expect(elapsedWords(4 * 3600 + 59 * 60 + 59)).toBe("4 h 59 min");
  });

  test("a negative or odd figure reads as zero", () => {
    expect(elapsedWords(-5)).toBe("0 s");
    expect(elapsedWords(Number.NaN)).toBe("0 s");
  });
});

describe("the line that says what a request waits for", () => {
  test("next in line: the model is finishing a step for someone else", () => {
    expect(waitingLine(1)).toBe("Waiting for the model: Jarvis is finishing a step for someone else");
    expect(waitingLine(2)).toBe("Waiting for the model: Jarvis is finishing a step for someone else");
  });

  test("more than one request ahead says how the wait goes", () => {
    expect(waitingLine(4)).toBe(
      "Waiting for the model: Jarvis is finishing a step for someone else. 3 requests ahead, each waits one step",
    );
  });

  test("never says behind", () => {
    for (const place of [1, 2, 3, 9]) expect(waitingLine(place)).not.toMatch(/behind/i);
  });

  test("an odd place counts as next", () => {
    expect(waitingLine(0)).toBe(waitingLine(1));
    expect(waitingLine(Number.NaN)).toBe(waitingLine(1));
  });
});

describe("the composer's queue", () => {
  test("is headed Your next messages", () => {
    expect(queueHeading()).toBe("Your next messages");
  });

  test("says when it sends, with the working time of a long run", () => {
    expect(queueLine({})).toBe("Sends when Jarvis finishes");
    expect(queueLine({ workedSeconds: 20 })).toBe("Sends when Jarvis finishes");
    expect(queueLine({ workedSeconds: 42 * 60 })).toBe("Sends when Jarvis finishes, working 42 min");
  });

  test("names the chat when the run is in another one", () => {
    expect(queueLine({ elsewhere: "Site rebuild" })).toBe("Sends when Jarvis finishes in Site rebuild");
  });

  test("shares no words with the server's line", () => {
    const server = waitingLine(5).toLowerCase();
    for (const word of ["waiting", "model", "someone", "ahead"]) {
      expect(queueLine({ workedSeconds: 3600 }).toLowerCase()).not.toContain(word);
    }
    expect(server).not.toContain("next messages");
  });
});

describe("a run in another chat", () => {
  test("names the chat and the time", () => {
    expect(otherRunLine("Site rebuild", 42 * 60)).toBe("Jarvis is working in Site rebuild, 42 min");
  });

  test("an untitled chat is named as one", () => {
    expect(otherRunLine("", 90)).toBe("Jarvis is working in another chat, 1 min");
  });
});

describe("the context figure", () => {
  test("is the used tokens over the window, with a rounded share", () => {
    expect(contextFigure({ used: 12300, window: 32768 })).toEqual({ pct: 38, level: "" });
  });

  test("raises no alarm for a filling window, which Jarvis compacts by itself", () => {
    expect(contextFigure({ used: 80, window: 100 }).level).toBe("");
    expect(contextFigure({ used: 89, window: 100 }).level).toBe("");
  });

  test("says from 90 per cent that a compaction is near", () => {
    expect(contextFigure({ used: 90, window: 100 }).level).toBe("near");
    expect(contextFigure({ used: 100, window: 100 }).level).toBe("near");
  });

  test("never passes 100", () => {
    expect(contextFigure({ used: 300, window: 100 }).pct).toBe(100);
    expect(contextFigure({ used: 3, window: 0 }).pct).toBe(0);
  });
});

describe("the tab title", () => {
  test("shows the stage while a run works", () => {
    expect(tabTitle({ base: "Site · Jarvis Chat", stage: "Working…", busy: true, unread: "" })).toBe(
      "Working… · Site · Jarvis Chat",
    );
  });

  test("says how a run ended while the tab was hidden", () => {
    const base = "Site · Jarvis Chat";
    expect(tabTitle({ base, stage: "", busy: false, unread: "replied" })).toBe("● Done · Site · Jarvis Chat");
    expect(tabTitle({ base, stage: "", busy: false, unread: "stopped" })).toBe("● Stopped · Site · Jarvis Chat");
    expect(tabTitle({ base, stage: "", busy: false, unread: "failed" })).toBe("● Ended · Site · Jarvis Chat");
  });

  test("is the plain title when nothing happened", () => {
    expect(tabTitle({ base: "Jarvis Chat", stage: "", busy: false, unread: "" })).toBe("Jarvis Chat");
  });
});
