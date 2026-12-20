import { describe, expect, test } from "bun:test";
import { composerLayout, keepsComposerFocus, wrapsInline } from "../src/lib/composerFocus";

describe("the composer's tree", () => {
  test("is one of three: empty chat wide, empty chat narrow, the conversation", () => {
    expect(composerLayout({ isEmpty: true, isMobileLayout: false })).toBe("empty-wide");
    expect(composerLayout({ isEmpty: true, isMobileLayout: true })).toBe("empty-narrow");
    expect(composerLayout({ isEmpty: false, isMobileLayout: true })).toBe("conversation");
    expect(composerLayout({ isEmpty: false, isMobileLayout: false })).toBe("conversation");
  });
});

describe("focus when the composer moves to another tree", () => {
  const moved = { before: "empty-wide", after: "conversation", hadFocus: true, lost: true } as const;

  test("the box takes focus again when it was in the composer and the move dropped it", () => {
    expect(keepsComposerFocus(moved)).toBe(true);
    expect(keepsComposerFocus({ ...moved, before: "empty-narrow" })).toBe(true);
  });

  test("focus that was elsewhere, or did not drop, is not taken", () => {
    expect(keepsComposerFocus({ ...moved, hadFocus: false })).toBe(false);
    expect(keepsComposerFocus({ ...moved, lost: false })).toBe(false);
  });

  test("no move, no focus: nothing is taken on load or when the layout did not change", () => {
    expect(keepsComposerFocus({ ...moved, after: "empty-wide" })).toBe(false);
  });
});

test("a mobile draft expands on wrapping, ignoring fractional one-line rounding", () => {
  const style = { lineHeight: "22.4px", paddingTop: "11px", paddingBottom: "11px" };
  expect(wrapsInline(45, style)).toBe(false);
  expect(wrapsInline(67, style)).toBe(true);
});
