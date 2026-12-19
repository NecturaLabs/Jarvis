import { describe, expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { NoticeLine } from "../src/components/NoticeLine";

describe("the notice line above the composer", () => {
  test("is on the page and empty when there is nothing to say", () => {
    expect(renderToStaticMarkup(<NoticeLine notice={null} />)).toBe('<div role="status" class="sr-only"></div>');
  });

  test("says its words in a status line", () => {
    const html = renderToStaticMarkup(<NoticeLine notice={{ text: "Stopped. Sending your next message." }} />);
    expect(html).toContain('role="status"');
    expect(html).toContain("Stopped. Sending your next message.");
    expect(html).not.toContain("<button");
  });

  test("offers Undo as a real button when there is a way back", () => {
    const html = renderToStaticMarkup(<NoticeLine notice={{ text: "Removed: Also add tests", undo: () => undefined }} />);
    expect(html).toContain("<button");
    expect(html).toContain("Undo");
    expect(html).toContain("queue-action");
  });

  test("gives way to an error", () => {
    expect(renderToStaticMarkup(<NoticeLine notice={{ text: "Stopped." }} hidden />)).toBe('<div role="status" class="sr-only"></div>');
  });
});
