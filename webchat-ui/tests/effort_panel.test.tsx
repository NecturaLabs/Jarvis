import { describe, expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { EffortPanel, stepChoice } from "../src/components/EffortPanel";

describe("the effort picker", () => {
  test("offers each effort as one choice to click, the chosen one checked", () => {
    const html = renderToStaticMarkup(
      <EffortPanel id="p" effort="medium" onChange={() => {}} onClose={() => {}} />,
    );
    expect(html).toContain('role="radiogroup"');
    expect((html.match(/role="radio"/g) ?? []).length).toBe(4);
    expect(html).toMatch(/aria-checked="true"[^>]*>Medium</);
    expect(html).not.toContain('type="range"');
  });

  test("arrow keys move the choice and wrap, mirrored right to left", () => {
    expect(stepChoice(1, "ArrowRight", 4)).toBe(2);
    expect(stepChoice(3, "ArrowRight", 4)).toBe(0);
    expect(stepChoice(0, "ArrowLeft", 4)).toBe(3);
    expect(stepChoice(1, "ArrowRight", 4, true)).toBe(0);
    expect(stepChoice(2, "Home", 4)).toBe(0);
    expect(stepChoice(0, "End", 4)).toBe(3);
    expect(stepChoice(0, "a", 4)).toBeNull();
  });
});
