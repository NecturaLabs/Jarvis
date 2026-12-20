import { describe, expect, test } from "bun:test";
import { canRenameChat, chatRows, mergeChatList, provisionalTitle, settleChatRow, validateChatTitle, waitForChatTitle } from "../src/lib/chatTitles";

describe("chat titles", () => {
  test("only saved rows are renameable, regardless of automatic title activity", () => {
    const optimistic = { id: "new", title: "First message", unsaved: true } as const;
    const existing = { id: "existing", title: "First message", title_pending: true };
    const rows = [optimistic, existing];
    expect(canRenameChat(optimistic)).toBe(false);
    expect(canRenameChat(existing)).toBe(true);
    expect(canRenameChat(undefined)).toBe(false);

    const afterDone = settleChatRow(rows, "new", true);
    expect(afterDone[0]).toEqual({ id: "new", title: "First message" });
    expect(canRenameChat(afterDone[0])).toBe(true);
    expect(afterDone[1]).toBe(existing);

    expect(settleChatRow(rows, "new", false)).toEqual([existing]);
    expect(settleChatRow(rows, "existing", false)).toBe(rows);
    expect(settleChatRow(afterDone, "new", false)).toBe(afterDone);
  });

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

describe("chats that only hold a queue", () => {
  const saved = { id: "s", title: "Saved" };
  const waiting = { id: "w", title: "First queued words", waiting: 2 };

  test("the server's waiting rows are not saved: they cannot be renamed and go when the queue is empty", () => {
    const rows = chatRows([waiting, saved]);
    expect(rows[0]).toEqual({ ...waiting, unsaved: true });
    expect(canRenameChat(rows[0])).toBe(false);
    expect(rows[1]).toBe(saved);
    expect(settleChatRow(rows, "w", false)).toEqual([saved]);
  });

  test("a refresh keeps the page's own unsaved rows and takes the server's list, without a row twice", () => {
    const own = { id: "n", title: "New chat", unsaved: true } as const;
    const same = { id: "w", title: "New chat", unsaved: true } as const;
    expect(mergeChatList([own, same, saved], chatRows([waiting, saved]))).toEqual([
      own,
      { ...waiting, unsaved: true },
      saved,
    ]);
  });

  test("a waiting row the server no longer lists is dropped, not kept as the page's own", () => {
    expect(mergeChatList([{ ...waiting, unsaved: true }, saved], chatRows([saved]))).toEqual([saved]);
  });
});

describe("a new chat whose first reply still runs", () => {
  const saved = { id: "s", title: "Saved" };
  const running = { id: "r", title: "A first question", running: true };

  test("the server lists it after a reload as a row not saved yet", () => {
    const rows = chatRows([running, saved]);
    expect(rows[0]).toEqual({ ...running, unsaved: true });
    expect(canRenameChat(rows[0])).toBe(false);
  });

  test("once the server no longer lists it, a refresh drops it", () => {
    expect(mergeChatList(chatRows([running, saved]), chatRows([saved]))).toEqual([saved]);
  });
});

describe("the title a chat has before the server names it", () => {
  test("is the first words on one line, as the server lists a queue-only chat", () => {
    expect(provisionalTitle("  Queued  from\nthe new\tchat  ")).toBe("Queued from the new chat");
  });

  test("is cut at the server's 72 characters, without a trailing space", () => {
    const title = provisionalTitle(`${"word ".repeat(30)}end`);
    expect(Array.from(title).length).toBeLessThanOrEqual(72);
    expect(title.endsWith(" ")).toBe(false);
    expect(title.startsWith("word word")).toBe(true);
  });

  test("drops control characters and counts characters, not UTF-16 units", () => {
    expect(provisionalTitle("a\u0000b\u200bc")).toBe("abc");
    expect(Array.from(provisionalTitle("😀".repeat(80))).length).toBe(72);
  });

  test("is 'New chat' when no words are left", () => {
    expect(provisionalTitle("   ")).toBe("New chat");
    expect(provisionalTitle("")).toBe("New chat");
  });
});


test("a saved reply recovered before started creates its missing chat row only once", () => {
  const recovered = settleChatRow([], "new", true, "Recovered");
  expect(recovered).toEqual([{ id: "new", title: "Recovered" }]);
  expect(settleChatRow(recovered, "new", true, "Later")).toBe(recovered);
});
