import { describe, expect, test } from "bun:test";
import { validateChatTitle, waitForChatTitle } from "../src/lib/chatTitles";

describe("chat titles", () => {
  test("manual titles trim whitespace and reject an empty value", () => {
    expect(validateChatTitle("  שלום Jarvis  ")).toBe("שלום Jarvis");
    expect(() => validateChatTitle(" \t ")).toThrow("Enter a chat title.");
  });

  test("waits for the exact chat and stops after its pending flag clears", async () => {
    let attempts = 0;
    const load = async () => [
      { id: "other", title: "Don't use this title" },
      ++attempts === 1
        ? { id: "target", title: "First message", title_pending: true }
        : { id: "target", title: "Generated title" },
    ];
    expect(await waitForChatTitle("target", load, () => true, async () => {})).toBe("Generated title");
    expect(attempts).toBe(2);
  });

  test("an in-flight poll cannot overwrite a manual rename or cross sessions", async () => {
    let current = true;
    const load = async () => {
      current = false;
      return [{ id: "target", title: "Old title" }];
    };
    expect(await waitForChatTitle("target", load, () => current, async () => {})).toBeUndefined();
  });

  test("stops when the target is missing or the retry budget is exhausted", async () => {
    let attempts = 0;
    const loadMissing = async () => { attempts += 1; return []; };
    expect(await waitForChatTitle("missing", loadMissing, () => true, async () => {})).toBeUndefined();
    expect(attempts).toBe(1);

    const pauses: number[] = [];
    const pending = async () => [{ id: "target", title: "First message", title_pending: true }];
    expect(await waitForChatTitle("target", pending, () => true, async (ms) => {
      pauses.push(ms);
    })).toBeUndefined();
    expect(pauses).toEqual([700, 1500, 3000, 6000, 12000, 20000]);
  });
});
