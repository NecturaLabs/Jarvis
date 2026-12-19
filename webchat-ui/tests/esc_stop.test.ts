import { describe, expect, test } from "bun:test";
import { MODAL_OPEN, escStopsReply, modalOpen, type EscTarget } from "../src/lib/escStop";

const plain = (tagName = "DIV", overlay = false): EscTarget => ({
  tagName,
  closest: () => (overlay ? {} : null),
});
const base = {
  key: "Escape", defaultPrevented: false, isComposing: false, busy: true, modalOpen: false,
  alt: false, ctrl: false, meta: false, shift: false, target: plain("BODY"),
};

describe("Esc stops a running reply from anywhere on the page", () => {
  test("with focus on the page itself", () => {
    expect(escStopsReply(base)).toBe(true);
    expect(escStopsReply({ ...base, target: null })).toBe(true);
  });

  test("on a button or a link", () => {
    expect(escStopsReply({ ...base, target: plain("BUTTON") })).toBe(true);
    expect(escStopsReply({ ...base, target: plain("A") })).toBe(true);
  });

  test("only while a reply runs, and only for Esc without modifiers", () => {
    expect(escStopsReply({ ...base, busy: false })).toBe(false);
    expect(escStopsReply({ ...base, key: "Enter" })).toBe(false);
    for (const mod of ["alt", "ctrl", "meta", "shift"] as const) expect(escStopsReply({ ...base, [mod]: true })).toBe(false);
  });

  test("not when something already handled the key, or while composing text", () => {
    expect(escStopsReply({ ...base, defaultPrevented: true })).toBe(false);
    expect(escStopsReply({ ...base, isComposing: true })).toBe(false);
  });

  test("not from a text field: it keeps its own Esc (the composer stops by itself)", () => {
    for (const tag of ["TEXTAREA", "SELECT"]) expect(escStopsReply({ ...base, target: plain(tag) })).toBe(false);
    expect(escStopsReply({ ...base, target: { ...plain("INPUT"), type: "text" } })).toBe(false);
    expect(escStopsReply({ ...base, target: { ...plain("DIV"), isContentEditable: true } })).toBe(false);
    expect(escStopsReply({ ...base, target: { ...plain("INPUT"), type: "checkbox" } })).toBe(true);
  });

  test("not from inside a dialog, menu, listbox or popover", () => {
    expect(escStopsReply({ ...base, target: plain("BUTTON", true) })).toBe(false);
  });

  test("not while a modal dialog or the open drawer is on the page", () => {
    expect(escStopsReply({ ...base, modalOpen: true })).toBe(false);
  });
});

describe("what counts as open", () => {
  test("asks the page with the selector for dialogs and open popovers, not shut ones", () => {
    const asked: string[] = [];
    expect(modalOpen({ querySelector: (selector) => (asked.push(selector), null) })).toBe(false);
    expect(modalOpen({ querySelector: () => ({}) })).toBe(true);
    expect(asked).toEqual([MODAL_OPEN]);
    expect(MODAL_OPEN).toContain('[popover]:popover-open');
    expect(MODAL_OPEN).toContain('[role="dialog"]:not([popover])');
  });
});
