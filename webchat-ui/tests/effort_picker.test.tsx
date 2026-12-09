import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { renderToStaticMarkup } from "react-dom/server";
import { EffortGlyph, EffortPicker, blurCloses, changedLevel } from "../src/components/EffortPicker";

describe("the effort picker", () => {
  test("a trigger names the level and opens a panel with a four-stop slider on it", () => {
    const html = renderToStaticMarkup(<EffortPicker effort="medium" onChange={() => {}} />);
    expect(html).toMatch(/aria-haspopup="dialog"[^>]*aria-label="Thinking effort: Medium"/);
    expect(html).toMatch(/popovertarget="([^"]+)"[\s\S]*id="\1" popover="auto" role="dialog"/i);
    const slider = html.match(/<input[^>]*type="range"[^>]*>/)?.[0] ?? "";
    for (const attr of ['min="0"', 'max="3"', 'step="1"', 'value="2"', 'aria-valuetext="Medium"']) {
      expect(slider).toContain(attr);
    }
    expect(html).toContain("Thinks before each answer. Slower, steadier on harder requests.");
    expect(html).toContain("New chats start at Low.");
  });

  test("each stop's name sits under the slider, the current one stressed", () => {
    const html = renderToStaticMarkup(<EffortPicker effort="high" onChange={() => {}} />);
    const panel = html.slice(html.indexOf('type="range"'));
    for (const name of ["Off", "Low", "Medium", "High"]) expect(panel).toContain(`>${name}</button>`);
    expect(panel).toMatch(/font-semibold text-foreground">High<\/button>/);
  });

  test("on a crowded phone composer the trigger keeps its name for screen readers", () => {
    const html = renderToStaticMarkup(<EffortPicker effort="high" iconOnly onChange={() => {}} />);
    expect(html).toContain('aria-label="Thinking effort: High"');
    // Only the bars show; the name is in the button's label, not in text that would widen it.
    const trigger = html.slice(0, html.indexOf("</button>"));
    expect(trigger).not.toContain(">High<");
  });

  test("the trigger stacks every short name in one cell, only the current one shown", () => {
    const html = renderToStaticMarkup(<EffortPicker effort="medium" onChange={() => {}} />);
    const trigger = html.slice(0, html.indexOf("</button>"));
    for (const name of ["Off", "Low", "Med", "High"]) expect(trigger).toContain(`>${name}<`);
    expect((trigger.match(/class="\[grid-area:1\/1\] invisible"/g) ?? []).length).toBe(3);
    expect(trigger).toMatch(/class="\[grid-area:1\/1\]">Med</);
    // The full name is the button's label; no chevron sits after the name to leave a gap.
    expect(trigger).toContain('aria-label="Thinking effort: Medium"');
    expect(trigger).not.toContain("lucide-chevron");
  });

  test("the panel names the level once, in its stop, not again in a heading", () => {
    const html = renderToStaticMarkup(<EffortPicker effort="low" onChange={() => {}} />);
    const panel = html.slice(html.indexOf('role="dialog"'));
    expect(panel).not.toContain("<output");
    expect((panel.match(/>Low</g) ?? []).length).toBe(1);
  });

  test("the glyph lights one bar per level above Off", () => {
    const lit = (level: "none" | "low" | "medium" | "high") =>
      (renderToStaticMarkup(<EffortGlyph level={level} />).match(/data-lit="true"/g) ?? []).length;
    expect([lit("none"), lit("low"), lit("medium"), lit("high")]).toEqual([0, 1, 2, 3]);
  });

  test("setting the level already set, or a position past the stops, changes nothing", () => {
    expect(changedLevel("low", "low")).toBeNull();
    expect(changedLevel("low", undefined)).toBeNull();
    expect(changedLevel("low", "high")).toBe("high");
  });

  test("focus leaving for outside the picker closes the panel; moving within it does not", () => {
    const trigger = { id: "trigger" } as unknown as Node;
    const slider = { id: "slider" } as unknown as Node;
    const elsewhere = { id: "send" } as unknown as Node;
    const parts = [
      { contains: (node: Node) => node === slider },
      { contains: (node: Node) => node === trigger },
    ];
    expect(blurCloses(elsewhere, parts)).toBe(true);
    expect(blurCloses(slider, parts)).toBe(false);
    expect(blurCloses(trigger, parts)).toBe(false);
    // Focus going nowhere (a click on the page) is left to the popover's own light dismiss.
    expect(blurCloses(null, parts)).toBe(false);
  });

  test("the panel stays anchored above its button in a short window", () => {
    const css = readFileSync(new URL("../src/index.css", import.meta.url), "utf8");
    const panel = css.slice(css.indexOf("/* Thinking effort: a small panel"), css.indexOf("/* The slider:"));
    // It takes the room above its button and scrolls, instead of falling through to a fallback.
    expect(panel).toMatch(/max-block-size:\s*calc\(100% - 1rem\)/);
    // No fallback stretches it across the window (what a short window once showed).
    expect(panel).not.toMatch(/inset-inline:\s*1rem/);
    expect(panel).toMatch(/@media \(max-height: 30rem\)\s*\{\s*\.effort-about \{ display: none; \}/);
  });
});
