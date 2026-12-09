import { expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { renderToStaticMarkup } from "react-dom/server";
import { StepLog, ThinkingStatus } from "../src/components/StepLog";
import type { StepItem } from "../src/types";

const steps: StepItem[] = [
  { step_id: 1, action: "thought", label: "Thinking", status: "done", text: "Search first.", seconds: 2 },
  {
    step_id: 2, action: "page", label: "Reading a web page", status: "done", name: "Fetch",
    call: "docs.example.org/page", input: "url: https://docs.example.org/page", summary: "Read 120 words",
    output: "line one\nline two", seconds: 1.6,
  },
  {
    step_id: 3, action: "command", label: "Running a workspace command", status: "done", name: "Bash",
    call: "ls", input: "command: ls", summary: "a", output: "a\nb\nc\nd",
  },
  { step_id: 4, action: "page", label: "Reading a web page", status: "failed", name: "Fetch", call: "x.org", summary: "Timed out after 15 s" },
  { step_id: 5, action: "read", label: "Reading a file", status: "blocked", detail: "notes.md" },
];

test("each step is one line with its name, argument, time and result, in order", () => {
  const html = renderToStaticMarkup(<StepLog steps={steps} />);
  const rows = html.match(/<li\b[\s\S]*?<\/li>/g) ?? [];
  expect(rows).toHaveLength(5);
  expect(rows[0]).toContain("Thought for 2.0s");
  expect(rows[1]).toContain("<b>Fetch</b>");
  const text = (row: string) => row.replace(/<[^>]+>/g, "");
  expect(text(rows[1])).toContain("Fetch(docs.example.org/page)");
  expect(rows[1]).toContain("1.6s");
  expect(rows[1]).toContain("Read 120 words");
  expect(rows[3]).toContain("Timed out after 15 s");
  expect(rows[4]).toContain("Not run");
  expect(text(rows[4])).toContain("(notes.md)");
});

test("the chevron that opens a step stays on the line of what ends the call", () => {
  const html = renderToStaticMarkup(<StepLog steps={steps} />);
  const rows = html.match(/<li\b[\s\S]*?<\/li>/g) ?? [];
  // After the argument: the closing parenthesis and the chevron never part.
  expect(rows[1]).toMatch(/<span class="step-tail">\)<svg[^>]*step-chev/);
  // A call with nothing in parentheses keeps it beside its name.
  const bare = renderToStaticMarkup(<StepLog steps={[
    { step_id: 9, action: "time", label: "Checking the time", status: "done", name: "Time", input: "zone: UTC" },
  ]} />);
  expect(bare).toMatch(/<span class="step-tail"><b>Time<\/b><svg[^>]*step-chev/);
});

test("a reply's thoughts are one row at the top, each later thought added to it", () => {
  const html = renderToStaticMarkup(<StepLog steps={[
    ...steps.slice(0, 2),
    { step_id: 6, action: "thought", label: "Thinking", status: "done", text: "Now read the page.", seconds: 1.5 },
  ]} />);
  const rows = html.match(/<li\b[\s\S]*?<\/li>/g) ?? [];
  expect(rows).toHaveLength(2);
  expect(rows[0]).toContain("Thought for 3.5s");
  expect(rows[0]!.indexOf("Search first.")).toBeLessThan(rows[0]!.indexOf("Now read the page."));
  expect(rows[1]).toContain("<b>Fetch</b>");
});

test("a step opens to its full arguments and numbered result; a command shows a peek", () => {
  const html = renderToStaticMarkup(<StepLog steps={steps} />);
  const fetch = (html.match(/<li\b[\s\S]*?<\/li>/g) ?? [])[1]!;
  expect(fetch).toContain("<details");
  expect(fetch).toContain('aria-label="Arguments"');
  expect(fetch).toContain("url: https://docs.example.org/page");
  expect(fetch).toContain('class="step-ln">2</span>');
  expect(fetch).not.toContain(" open");
  const bash = (html.match(/<li\b[\s\S]*?<\/li>/g) ?? [])[2]!;
  expect(bash).toContain("a\nb</pre>");
  expect(bash).toContain("… +2 lines");
  // A step with nothing more to show does not pretend to open.
  const blocked = (html.match(/<li\b[\s\S]*?<\/li>/g) ?? [])[4]!;
  expect(blocked).not.toContain("<details");
});

test("the working line is announced and shows Jarvis's mark", () => {
  const html = renderToStaticMarkup(<ThinkingStatus />);
  expect(html).toContain('role="status"');
  expect(html).toContain('<span lang="en">Thinking…</span>');
  expect(html).toContain("step-mark-live");
  expect(html).toContain('aria-hidden="true">0s</span>');
});

test("in Hebrew the thinking label and timer are prose in the sans, which has Hebrew letters", () => {
  const thought = renderToStaticMarkup(<StepLog steps={[steps[0]!]} lang="he" />);
  expect(thought).toContain('class="step-call" lang="he"');
  expect(renderToStaticMarkup(<ThinkingStatus lang="he" />)).toContain('class="step-status-time" lang="he"');
  // The mono face has no Hebrew: the stylesheet sets both upright in the sans for Hebrew and Arabic.
  const css = readFileSync(new URL("../src/index.css", import.meta.url), "utf8");
  const rule = css.split("\n").find((line) => line.includes(".step-status-time:is(:lang(he), :lang(ar))")) ?? "";
  expect(rule).toContain(".step-thought .step-call:is(:lang(he), :lang(ar))");
  expect(rule).toContain("font-family: var(--font-sans-stack)");
  expect(rule).toContain("font-style: normal");
});
