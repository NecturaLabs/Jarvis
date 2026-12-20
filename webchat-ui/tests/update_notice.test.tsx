import { describe, expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { UPDATE_TEXT, UpdateNotice } from "../src/components/UpdateNotice";
import { draftRestorable, keepNote, takeNote, withDeadline } from "../src/lib/updateDraft";

const render = (shown: boolean) =>
  renderToStaticMarkup(<UpdateNotice shown={shown} onReload={() => {}} onDismiss={() => {}} />);

describe("the update notice", () => {
  test("its live region is on the page before there is anything to say", () => {
    // A live region added together with its words may not be announced at all.
    const hidden = render(false);
    expect(hidden).toMatch(/<div role="status"[^>]*><\/div>/);
    expect(hidden).not.toContain("update-notice");
  });

  test("shown, the region carries only the words, and the card offers Reload and a named dismiss", () => {
    const html = render(true);
    const region = html.match(/<div role="status"[^>]*>([^<]*)<\/div>/)?.[1] ?? "";
    expect(region.startsWith(UPDATE_TEXT)).toBe(true);
    const card = html.slice(html.indexOf("update-notice"));
    expect(card.match(/<button/g)?.length).toBe(2);
    expect(card).toContain('aria-label="Dismiss update notice"');
    // The card's buttons are not in the live region, so their names are not read with the words.
    expect(region).not.toContain("Dismiss");
  });

  test("it floats in a zero-height layer, so the page under it does not move when it appears", () => {
    const layer = render(true).match(/<div class="([^"]*)"><div class="[^"]*absolute/)?.[1] ?? "";
    expect(layer.split(" ")).toContain("h-0");
  });
});

function memoryStore() {
  const items = new Map<string, string>();
  return {
    items,
    getItem: (key: string) => items.get(key) ?? null,
    setItem: (key: string, value: string) => void items.set(key, value),
    removeItem: (key: string) => void items.delete(key),
  };
}

describe("the draft kept across a reload for an update", () => {
  test("comes back once", () => {
    const store = memoryStore();
    keepNote({ text: "half a question", images: "tab-key" }, store);
    expect(takeNote(store)).toEqual({ text: "half a question", images: "tab-key" });
    expect(takeNote(store)).toEqual({ text: "", images: null });
  });

  test("an empty message box keeps nothing", () => {
    const store = memoryStore();
    keepNote({ text: "  \n", images: null }, store);
    expect(store.items.size).toBe(0);
  });

  test("anything else under its key reads as no draft, and is cleared", () => {
    const store = memoryStore();
    for (const raw of ["not json", "null", "[1,2]", '{"text":5,"images":true}']) {
      store.setItem("jarvis-update-draft", raw);
      expect(takeNote(store)).toEqual({ text: "", images: null });
    }
    expect(store.items.size).toBe(0);
  });

  test("storage the browser refuses loses only the draft", () => {
    const refusing = {
      getItem: () => {
        throw new Error("blocked");
      },
      setItem: () => {
        throw new Error("blocked");
      },
      removeItem: () => {
        throw new Error("blocked");
      },
    };
    expect(() => keepNote({ text: "kept?", images: null }, refusing)).not.toThrow();
    expect(takeNote(refusing)).toEqual({ text: "", images: null });
    expect(takeNote(null)).toEqual({ text: "", images: null });
  });

  test("waits for sign-in and the terms before it is taken back, and for a running reply to end", () => {
    // Taking it earlier would spend it on a sign-in page or the terms, where it cannot be used.
    expect(draftRestorable(null, false)).toBe(false);
    expect(draftRestorable({ name: null }, false)).toBe(false);
    expect(draftRestorable({ name: "someone", consented: false }, false)).toBe(false);
    expect(draftRestorable({ name: "someone", consented: true }, true)).toBe(false);
    expect(draftRestorable({ name: "someone", consented: true }, false)).toBe(true);
  });

  test("keeping it never holds the reload past its deadline", async () => {
    let settled = false;
    await withDeadline(new Promise(() => {}), 5).then(() => (settled = true));
    expect(settled).toBe(true);
    // Work that ends first ends the wait at once.
    const started = performance.now();
    await withDeadline(Promise.resolve(), 10_000);
    expect(performance.now() - started).toBeLessThan(1000);
  });
});

test("reload never restores another profile's chat text or attachment key", () => {
  const store = memoryStore();
  const note = { text: "draft", images: "example-key" };
  for (const scope of ["other-profile", "other-chat"]) {
    keepNote(note, store, "original");
    expect(takeNote(store, scope)).toEqual({ text: "", images: null });
  }
  keepNote(note, store, "original");
  expect(takeNote(store, "original")).toEqual(note);
});
