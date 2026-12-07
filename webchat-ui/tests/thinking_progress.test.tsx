import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { observedPhase, ThinkingProgress } from "../src/components/ThinkingProgress";
import type { StepItem } from "../src/types";

const done: StepItem = { action: "page", label: "Reading a page", status: "done" };

test("thinking only advances to observed stages", () => {
  expect(observedPhase([], null, false)).toBe("considering");
  expect(observedPhase([{ ...done, status: "running" }], null, false)).toBe("using-tools");
  expect(observedPhase([done], { label: "Thinking" }, false)).toBe("reviewing");
  expect(observedPhase([{ ...done, status: "failed" }], { label: "Thinking" }, false)).toBe("considering");
  expect(observedPhase([done], { label: "Thinking" }, true)).toBe("writing");
});

test("live status does not expose progress fields as thought text", () => {
  const output = renderToStaticMarkup(
    <ThinkingProgress live hasReply={false} steps={[done]} progress={{ label: "Thinking", rate: "99 tok/s" }} />,
  );
  expect(output).toContain("Tool results received");
  expect(output).toContain('aria-expanded="true"');
  expect(output).not.toContain("tok/s");
  expect(renderToStaticMarkup(<ThinkingProgress live={false} hasReply steps={[done]} />)).toBe("");
});

test("a quick answer has live status without a disappearing focus target", () => {
  const output = renderToStaticMarkup(<ThinkingProgress live hasReply={false} steps={[]} />);
  expect(output).toContain('role="status"');
  expect(output).toContain("Thinking");
  expect(output).not.toContain("<button");
});
