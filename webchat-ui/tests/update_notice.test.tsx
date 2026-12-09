import { describe, expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { UPDATE_TEXT, UpdateNotice } from "../src/components/UpdateNotice";
import { keepNote, takeNote } from "../src/lib/updateDraft";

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
    keepNote({ text: "half a question", images: true }, store);
    expect(takeNote(store)).toEqual({ text: "half a question", images: true });
    expect(takeNote(store)).toEqual({ text: "", images: false });
  });

  test("an empty message box keeps nothing", () => {
    const store = memoryStore();
    keepNote({ text: "  \n", images: false }, store);
    expect(store.items.size).toBe(0);
  });

  test("anything else under its key reads as no draft, and is cleared", () => {
    const store = memoryStore();
    for (const raw of ["not json", "null", "[1,2]", '{"text":5,"images":"yes"}']) {
      store.setItem("jarvis-update-draft", raw);
      expect(takeNote(store)).toEqual({ text: "", images: false });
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
    expect(() => keepNote({ text: "kept?", images: false }, refusing)).not.toThrow();
    expect(takeNote(refusing)).toEqual({ text: "", images: false });
    expect(takeNote(null)).toEqual({ text: "", images: false });
  });
});
