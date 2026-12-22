import { describe, expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { readFileSync } from "node:fs";
import { TypedTexts } from "../src/lib/typedTexts";

describe("what the composer's box holds", () => {
  test("a draft typed in the box is never written back, even when its render lands late", () => {
    const typed = new TypedTexts();
    typed.typed("h");
    typed.typed("he");
    typed.typed("hel");
    // The render of "he" lands after "hel" is already in the box: it must not set the box to "he".
    expect(typed.rendered("he")).toBe(true);
    expect(typed.rendered("hel")).toBe(true);
  });

  test("a draft set from outside is written to the box", () => {
    const typed = new TypedTexts();
    typed.typed("send this");
    expect(typed.rendered("")).toBe(false); // cleared on send
    expect(typed.rendered("/help ")).toBe(false); // a slash command chosen
  });

  test("after a draft set from outside, older typed drafts no longer count as typed", () => {
    const typed = new TypedTexts();
    typed.typed("a");
    expect(typed.rendered("dictated words")).toBe(false);
    expect(typed.rendered("a")).toBe(false);
  });

  test("the box takes its first text once and is not controlled by the draft", () => {
    // A controlled box (`value=`) let React write back a keystroke's stale draft: letters went missing.
    const source = readFileSync(new URL("../src/components/ChatView.tsx", import.meta.url), "utf8");
    const box = source.slice(source.indexOf("<textarea"), source.indexOf("/>", source.indexOf("<textarea")));
    expect(box).toContain("defaultValue={inputValue}");
    expect(box).not.toMatch(/\bvalue=\{/);
    expect(renderToStaticMarkup(<textarea defaultValue="draft" readOnly />)).toContain(">draft</textarea>");
  });

  test("the box is a text box with a command list, not a combobox a textarea may not be", () => {
    const source = readFileSync(new URL("../src/components/ChatView.tsx", import.meta.url), "utf8");
    const box = source.slice(source.indexOf("<textarea"), source.indexOf("/>", source.indexOf("<textarea")));
    expect(box).not.toMatch(/role="combobox"/);
    expect(box).not.toContain("aria-expanded");
    expect(box).toContain('aria-autocomplete="list"');
    expect(box).toContain("aria-activedescendant=");
  });

  test("the scrolling conversation is a named region: a focusable element needs a role for its name", () => {
    const source = readFileSync(new URL("../src/components/ChatView.tsx", import.meta.url), "utf8");
    const at = source.indexOf('aria-label="Conversation"');
    const open = source.slice(source.lastIndexOf("<div", at), at);
    expect(open).toContain("tabIndex={0}");
    expect(open).toContain('role="region"');
  });
});

test("the composer puts attachments before the message and voice after dictation", () => {
  const source = readFileSync(new URL("../src/components/ChatView.tsx", import.meta.url), "utf8");
  const controls = ['aria-label="Attach image"', "<textarea", "<DraftEffort", '"Dictate"', '"Start hands-free listening"', "</form>", "<EffortPicker"];
  const positions = controls.map(control => source.indexOf(control));
  expect(positions.every(position => position >= 0)).toBe(true);
  expect(positions).toEqual([...positions].sort((a, b) => a - b));
  const row = source.slice(source.indexOf('className="composer-row'), source.indexOf("</form>"));
  expect(row).not.toContain("isMobileLayout");
  expect(row).not.toContain("disabled=");
  expect(row).toContain("{canMic ? (");
  expect(row).toContain("{canMic && profile.hands_free ? (");
  expect(row).not.toContain("draft-mic");
  expect(row).not.toContain('busy && "hidden"');
  expect(source).toContain('enterKeyHint="send"');
  expect(source).not.toContain('type="submit"');
});
