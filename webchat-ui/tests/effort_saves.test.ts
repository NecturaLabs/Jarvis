import { describe, expect, test } from "bun:test";
import { latestEffortSaver } from "../src/lib/effort";
import type { EffortLevel } from "../src/types";

/** A save the test finishes by hand, in any order. */
function manualSaves() {
  const sent: { chat: string; level: EffortLevel; finish: () => void }[] = [];
  const save = (chat: string, level: EffortLevel) =>
    new Promise<void>((resolve) => sent.push({ chat, level, finish: resolve }));
  return { sent, save };
}

describe("saving a chat's effort while the slider moves", () => {
  test("only one save per chat is in flight, and the level kept last is the one chosen last", async () => {
    const { sent, save } = manualSaves();
    const keep = latestEffortSaver(save);
    keep("c1", "low");
    keep("c1", "medium");
    keep("c1", "high");
    // Dragging Off to High sends one save, not one per stop that could land out of order.
    expect(sent.map((s) => s.level)).toEqual(["low"]);
    sent[0].finish();
    await Promise.resolve();
    await Promise.resolve();
    // The steps passed through while it ran collapse into the last one.
    expect(sent.map((s) => s.level)).toEqual(["low", "high"]);
    sent[1].finish();
    await Promise.resolve();
    await Promise.resolve();
    expect(sent.length).toBe(2);
  });

  test("chats save independently, and a failed save still lets the next one go", async () => {
    const sent: string[] = [];
    let fail = true;
    const keep = latestEffortSaver(async (chat, level) => {
      sent.push(`${chat}:${level}`);
      if (fail) {
        fail = false;
        throw new Error("offline");
      }
    }, () => {});
    keep("c1", "high");
    keep("c2", "none");
    await new Promise((resolve) => setTimeout(resolve, 0));
    keep("c1", "low");
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(sent).toEqual(["c1:high", "c2:none", "c1:low"]);
  });
});
