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

test("only an explicit send uploads local previews, in order, for the unchanged draft", async () => {
  const { ImageSend, previewImage } = await import("../src/lib/workspaceState");
  const draft = new ChatDrafts().open();
  const calls: string[] = [];
  const upload = async (file: File) => { calls.push(file.name); return "id-" + file.name; };
  const files = ["a.png", "b.png"].map(name => new File(["sample"], name, {type:"image/png"}));
  const previews = files.map(previewImage);
  try {
    draft.images = previews;
    expect(calls).toEqual([]);
    expect(previews[0]!.url).toStartWith("blob:");
    const send = new ImageSend(draft);
    expect(send.matches({ ...draft })).toBe(false);
    expect(await send.upload(upload)).toEqual(["id-a.png", "id-b.png"]);
    expect(calls).toEqual(["a.png", "b.png"]);
    draft.text = "new words";
    expect(send.matches(draft)).toBe(false);
    draft.text = "";
    draft.images = previews.slice(1);
    expect(send.matches(draft)).toBe(false);
  } finally {
    for (const image of previews) URL.revokeObjectURL(image.url);
  }
});

test("cancelling during an upload leaves the draft intact and stops later uploads", async () => {
  const { ImageSend, previewImage } = await import("../src/lib/workspaceState");
  const draft = new ChatDrafts().open();
  draft.images = ["a.png", "b.png"].map(name => previewImage(new File(["x"], name)));
  const send = new ImageSend(draft);
  const uploaded: string[] = [];
  try {
    expect(await send.upload(async file => {
      uploaded.push(file.name);
      send.cancel();
      return "id";
    })).toBeNull();
    expect(uploaded).toEqual(["a.png"]);
    expect(send.matches(draft)).toBe(false);
    expect(draft.images).toHaveLength(2);
  } finally {
    for (const image of draft.images) URL.revokeObjectURL(image.url);
  }
});
