import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { renderToStaticMarkup } from "react-dom/server";
import { EffortGlyph, EffortPicker, blurCloses, changedLevel, stepChoice } from "../src/components/EffortPicker";

describe("the effort picker", () => {
  test("a trigger names the level and opens a menu of each level, the chosen one checked", () => {
    const html = renderToStaticMarkup(<EffortPicker effort="medium" onChange={() => {}} />);
    expect(html).toMatch(/aria-haspopup="menu"[^>]*aria-label="Thinking effort: Medium"/);
    expect(html).toMatch(/popovertarget="([^"]+)"[\s\S]*id="\1" popover="auto"/i);
    expect(html).toContain('role="menu"');
    expect((html.match(/role="menuitemradio"/g) ?? []).length).toBe(4);
    expect((html.match(/aria-checked="true"/g) ?? []).length).toBe(1);
    expect(html).toMatch(/aria-checked="true"[\s\S]*?>Medium</);
    expect(html).toContain("New chats start at Low.");
  });

  test("on a crowded phone composer the trigger keeps its name for screen readers", () => {
    const html = renderToStaticMarkup(<EffortPicker effort="high" iconOnly onChange={() => {}} />);
    expect(html).toContain('aria-label="Thinking effort: High"');
    expect(html).toMatch(/<span aria-hidden="true" class="[^"]*\bsr-only\b[^"]*"/);
  });

  test("the trigger holds every level's name, only the current one visible, so its width never changes", () => {
    const html = renderToStaticMarkup(<EffortPicker effort="low" onChange={() => {}} />);
    const trigger = html.slice(0, html.indexOf("</button>"));
    for (const name of ["Off", "Low", "Medium", "High"]) expect(trigger).toContain(`>${name}<`);
    expect((trigger.match(/class="\[grid-area:1\/1\] invisible"/g) ?? []).length).toBe(3);
    expect(trigger).toMatch(/class="\[grid-area:1\/1\]">Low</);
  });

  test("the glyph lights one bar per level above Off", () => {
    const lit = (level: "none" | "low" | "medium" | "high") =>
      (renderToStaticMarkup(<EffortGlyph level={level} />).match(/data-lit="true"/g) ?? []).length;
    expect([lit("none"), lit("low"), lit("medium"), lit("high")]).toEqual([0, 1, 2, 3]);
  });

  test("up and down move the focus through the menu and wrap; home and end jump", () => {
    expect(stepChoice(1, "ArrowDown", 4)).toBe(2);
    expect(stepChoice(3, "ArrowDown", 4)).toBe(0);
    expect(stepChoice(0, "ArrowUp", 4)).toBe(3);
    expect(stepChoice(2, "Home", 4)).toBe(0);
    expect(stepChoice(0, "End", 4)).toBe(3);
    // The menu is vertical: left and right leave the focus where it is.
    expect(stepChoice(1, "ArrowRight", 4)).toBeNull();
    expect(stepChoice(1, "ArrowLeft", 4)).toBeNull();
    expect(stepChoice(0, "a", 4)).toBeNull();
  });

  test("choosing the level already set changes nothing", () => {
    expect(changedLevel("low", "low")).toBeNull();
    expect(changedLevel("low", "high")).toBe("high");
  });

  test("focus leaving for outside the picker closes the menu; moving within it does not", () => {
    const trigger = { id: "trigger" } as unknown as Node;
    const row = { id: "row" } as unknown as Node;
    const elsewhere = { id: "send" } as unknown as Node;
    const parts = [
      { contains: (node: Node) => node === row },
      { contains: (node: Node) => node === trigger },
    ];
    expect(blurCloses(elsewhere, parts)).toBe(true);
    expect(blurCloses(row, parts)).toBe(false);
    expect(blurCloses(trigger, parts)).toBe(false);
    // Focus going nowhere (a click on the page) is left to the popover's own light dismiss.
    expect(blurCloses(null, parts)).toBe(false);
  });

  test("the menu stays anchored above its button in a short window", () => {
    const css = readFileSync(new URL("../src/index.css", import.meta.url), "utf8");
    const menu = css.slice(css.indexOf("/* Thinking effort: a menu"), css.indexOf(".effort-item {"));
    // It takes the room above its button and scrolls, instead of falling through to a fallback.
    expect(menu).toMatch(/max-block-size:\s*calc\(100% - 1rem\)/);
    // No fallback stretches it across the window (what a short window showed before).
    expect(menu).not.toMatch(/inset-inline:\s*1rem/);
    expect(menu).toMatch(/@media \(max-height: 34rem\)\s*\{\s*\.effort-about \{ display: none; \}/);
  });
});
