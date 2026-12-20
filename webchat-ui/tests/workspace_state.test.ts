import { expect, test } from "bun:test";
import { ChatDrafts, readDestination, workspaceUrl } from "../src/lib/workspaceState";

test("file links restore the folder and item without putting paths in server requests", () => {
  const path = "notes/a & b #1.md";
  const url = new URL(workspaceUrl("files", "chat-1", path), "https://example.invalid");
  expect(url.searchParams.get("chat")).toBe("chat-1");
  expect(url.search).not.toContain("notes");
  expect(readDestination(url)).toEqual({ view: "files", folder: "notes", item: path });
  expect(readDestination(new URL(workspaceUrl("files", undefined, "", "notes"), url)).folder).toBe("notes");
  expect(readDestination(new URL(workspaceUrl("artifacts", undefined, path), url)).item).toBe(path);
  expect(readDestination(new URL("/?view=unknown", url)).view).toBe("chat");
});

test("a pending upload and a new conversation each keep their own words", () => {
  const drafts = new ChatDrafts();
  const fresh = drafts.open(undefined);
  fresh.text = "unsent";
  const one = drafts.open("one");
  one.text = "attached";
  const two = drafts.open("two");
  expect(two.text).toBe("");
  one.images = [{ localId: "image", url: "blob:fixture" } as typeof one.images[number]];
  expect(two.images).toHaveLength(0);
  expect(drafts.open("one")).toEqual(one);
  expect(drafts.open(undefined).text).toBe("unsent");
  drafts.adopt("first");
  expect(drafts.open("first").text).toBe("unsent");
  expect(drafts.open(undefined).text).toBe("");
  drafts.clear();
  expect(drafts.open("one").images).toHaveLength(0);
  expect(drafts.open("first").text).toBe("");
});

test("stopping an unsaved first turn gives the provisional draft back to New chat", () => {
  const drafts = new ChatDrafts();
  const target = drafts.open();
  drafts.adopt("started");
  target.text = "follow-up";
  drafts.restore(target, "original");
  drafts.release("started");
  expect(drafts.open().text).toBe("original\n\nfollow-up");
  expect(drafts.open("started").text).toBe("");
});

test("late words are restored only to the draft that started the request", () => {
  const drafts = new ChatDrafts();
  const a = drafts.open("a");
  const b = drafts.open("b");
  b.text = "other";
  drafts.restore(a, "failed");
  expect(drafts.open("a").text).toBe("failed");
  expect(b.text).toBe("other");
  drafts.clear();
  drafts.restore(a, "obsolete");
  expect(drafts.open("a").text).toBe("");
});

test("artifacts live inside Files and legacy artifact links open the same item", () => {
  const base = "https://example.invalid";
  const path = "artifacts/plans/example.md";
  const url = new URL(workspaceUrl("artifacts", "one", path), base);
  expect(url.searchParams.get("view")).toBe("files");
  expect(url.hash).toContain("folder=artifacts");
  expect(readDestination(url).item).toBe(path);
  expect(readDestination(url).view).toBe("artifacts");
  expect(readDestination(new URL("/?view=artifacts#item=" + path, base))).toEqual(readDestination(url));
  expect(readDestination(new URL(workspaceUrl("files", undefined, "", "artifacts"), base)).view).toBe("files");
});

test("Speech recognizes bookmarks saved before the rename", () => {
  const base = "https://example.invalid";
  expect(workspaceUrl("voices")).toBe("/?view=speech");
  for (const alias of ["voices", "speech"]) {
    expect(readDestination(new URL("/?view=" + alias, base)).view).toBe("voices");
  }
});

test("the owner can bookmark Whitelist without exposing the account being edited", () => {
  const url = new URL(workspaceUrl("whitelist", "chat-1"), "https://example.invalid");
  expect(url.search).toBe("?chat=chat-1&view=whitelist");
  expect(readDestination(url)).toEqual({ view: "whitelist", item: "", folder: "" });
});
