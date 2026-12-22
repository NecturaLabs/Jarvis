import { afterEach, describe, expect, test } from "bun:test";
import { copyLabel, writeClipboard } from "../src/lib/useCopy";

const own = Object.getOwnPropertyDescriptor(navigator, "clipboard");
const clipboard = (value: unknown) => Object.defineProperty(navigator, "clipboard", { value, configurable: true });

afterEach(() => {
  if (own) Object.defineProperty(navigator, "clipboard", own);
  else delete (navigator as unknown as { clipboard?: unknown }).clipboard;
});

describe("copy buttons", () => {
  test("copy the text they were given", async () => {
    const written: string[] = [];
    clipboard({ writeText: async (text: string) => { written.push(text); } });
    expect(await writeClipboard("E = mc^2")).toBe(true);
    expect(written).toEqual(["E = mc^2"]);
  });

  test("report a refusal and a browser with no clipboard", async () => {
    clipboard({ writeText: async () => { throw new Error("denied"); } });
    expect(await writeClipboard("a")).toBe(false);
    clipboard(undefined);
    expect(await writeClipboard("a")).toBe(false);
  });

  test("say how it went, then their own words again", () => {
    expect(copyLabel("copied", "Copy CSV")).toBe("Copied");
    expect(copyLabel("failed", "Copy CSV")).toBe("Couldn’t copy");
    expect(copyLabel(null, "Copy CSV")).toBe("Copy CSV");
  });
});
