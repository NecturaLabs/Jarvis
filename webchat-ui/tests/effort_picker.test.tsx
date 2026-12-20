import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { renderToStaticMarkup } from "react-dom/server";
import { MobileEffort, EffortGlyph, EffortPicker, blurCloses, changedLevel, clickCloses, forgetsPressOnLeave, liftedOff, scriptPlacement } from "../src/components/EffortPicker";
import { EFFORT_ABOUT } from "../src/lib/effort";

describe("the effort picker", () => {
  test("a trigger names the level and opens a panel with a four-stop slider on it", () => {
    const html = renderToStaticMarkup(<EffortPicker effort="medium" onChange={() => {}} />);
    expect(html).toMatch(/aria-haspopup="dialog"[^>]*aria-label="Thinking effort: Medium"/);
    expect(html).toMatch(/popovertarget="([^"]+)"[\s\S]*id="\1" popover="auto" role="dialog"/i);
    const slider = html.match(/<input[^>]*type="range"[^>]*>/)?.[0] ?? "";
    for (const attr of ['min="0"', 'max="3"', 'step="1"', 'value="2"', 'aria-valuetext="Medium"']) {
      expect(slider).toContain(attr);
    }
  });

  test("the slider is described by its level's line, the panel's only paragraph", () => {
    for (const level of ["none", "low", "medium", "high"] as const) {
      const html = renderToStaticMarkup(<EffortPicker effort={level} onChange={() => {}} />);
      const panel = html.slice(html.indexOf('role="dialog"'));
      const described = panel.match(/<input[^>]*aria-describedby="([^"]+)"/)?.[1];
      const paragraphs = [...panel.matchAll(/<p id="([^"]+)"[^>]*>([^<]*)<\/p>/g)];
      expect(panel.match(/<p\b/g)?.length).toBe(1);
      expect(paragraphs.map(([, id, text]) => [id, text])).toEqual([[described, EFFORT_ABOUT[level]]]);
    }
  });

  test("the closed panel stays hidden: no display utility on the popover outside its open state", () => {
    // The browser hides a closed popover with its own `display: none`; a display utility on the
    // element (`grid`, `sm:flex`) overrides that and leaves the panel shown for good. Only one
    // scoped to the open popover (`open:grid`) may set its layout.
    const html = renderToStaticMarkup(<EffortPicker effort="low" onChange={() => {}} />);
    const popover = html.match(/<div[^>]*popover="auto"[^>]*>/)?.[0] ?? "";
    const classes = popover.match(/class="([^"]*)"/)?.[1].split(/\s+/) ?? [];
    expect(classes).toContain("effort-panel");
    const display = new Set(["block", "inline-block", "inline", "flex", "inline-flex", "grid", "inline-grid", "contents", "table", "flow-root", "list-item"]);
    const unscoped = classes.filter((c) => display.has(c.split(":").at(-1) ?? "") && !c.startsWith("open:"));
    expect(unscoped).toEqual([]);
  });

  test("each level's line is short enough to stay on one line, so the panel keeps its size", () => {
    // The panel's line holds about 46 characters at its narrowest (17.5rem); measured in a
    // browser, the longest of these takes 225 of its 246 pixels.
    for (const line of Object.values(EFFORT_ABOUT)) expect(line.length).toBeLessThanOrEqual(42);
  });

  test("without anchor positioning, the script places the panel as the stylesheet would", () => {
    const trigger = { left: 1024, right: 1098, top: 465 };
    // Above the trigger, end edges together, 8px between them.
    expect(scriptPlacement(trigger, null, { width: 280, height: 150 }, 1440)).toEqual({
      left: 818,
      top: 307,
      width: null,
      maxHeight: 441,
    });
    // A right-to-left message box, its buttons at its left end: the left edges line up instead.
    expect(scriptPlacement(trigger, null, { width: 280, height: 150 }, 1440, true).left).toBe(1024);
    // Too near the window's edge: kept 16px inside it.
    expect(scriptPlacement({ left: 40, right: 120, top: 465 }, null, { width: 280, height: 150 }, 1440).left).toBe(16);
    // A phone: on the message box, at its width, above its top rather than the trigger's.
    expect(scriptPlacement({ left: 109, right: 183, top: 732 }, { left: 12, right: 378, top: 681 }, { width: 366, height: 150 }, 390)).toEqual({
      left: 12,
      top: 523,
      width: 366,
      maxHeight: 657,
    });
    // A short window: capped to the room above, which it fills.
    expect(scriptPlacement({ left: 813, right: 887, top: 120 }, null, { width: 280, height: 150 }, 1024)).toEqual({
      left: 607,
      top: 16,
      width: null,
      maxHeight: 96,
    });
  });

  test("each stop's name sits under the slider, the current one stressed", () => {
    const html = renderToStaticMarkup(<EffortPicker effort="high" onChange={() => {}} />);
    const panel = html.slice(html.indexOf('type="range"'));
    for (const name of ["Off", "Low", "Medium", "High"]) expect(panel).toContain(`>${name}</button>`);
    expect(panel).toMatch(/font-semibold text-foreground">High<\/button>/);
  });

  test("the button and panel stay left to right inside a right-to-left message box", () => {
    // The composer turns right to left for a Hebrew message; the picker is English, like Send.
    const html = renderToStaticMarkup(<EffortPicker effort="low" onChange={() => {}} />);
    expect(html.match(/<button[^>]*aria-haspopup="dialog"[^>]*>/)?.[0]).toContain('dir="ltr"');
    expect(html.match(/<div[^>]*popover="auto"[^>]*>/)?.[0]).toContain('dir="ltr"');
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

  test("a click on the trigger closes a panel that was open when the press began", () => {
    // Even where the engine already closed it on the press, so the click must not open it again.
    expect(clickCloses(true)).toBe(true);
    // Closed at the press: the click opens it, by the browser's own toggle.
    expect(clickCloses(false)).toBe(false);
    // No press (Enter or Space): the browser's toggle opens or closes it.
    expect(clickCloses(null)).toBe(false);
  });

  test("a tap's pointerleave before its click does not make the trigger forget the press", () => {
    // A touchscreen fires `pointerleave` after `pointerup` with nothing down, before the click it
    // belongs to: forgetting the press there left the tap to the browser's toggle, which re-opened a
    // panel the press had just dismissed. Only a pointer dragged off with a button down forgets it.
    expect(forgetsPressOnLeave(0)).toBe(false);
    expect(forgetsPressOnLeave(1)).toBe(true);
  });

  test("a pointer lifted off the trigger forgets the press; one lifted on it does not", () => {
    const box = { left: 100, right: 150, top: 700, bottom: 738 };
    expect(liftedOff(box, 125, 719)).toBe(false);
    expect(liftedOff(box, 100, 700)).toBe(false);
    for (const [x, y] of [[99, 719], [151, 719], [125, 699], [125, 739]]) expect(liftedOff(box, x, y)).toBe(true);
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

test("the phone label pairs the assistant name with the current effort and opens Chat options", () => {
  for (const [level, label] of [["none", "Off"], ["low", "Low"], ["medium", "Medium"], ["high", "High"]] as const) {
    const html = renderToStaticMarkup(<MobileEffort name="Jarvis" level={level} onOpen={() => {}} />);
    expect(html).toContain(`aria-label="Jarvis ${label}, open Chat options"`);
    expect(html).toContain('aria-haspopup="dialog"');
    expect(html).toContain(">Jarvis</span>");
    expect(html).toContain(`>${label}</span>`);
    expect(html).not.toContain("<svg");
  }
});
