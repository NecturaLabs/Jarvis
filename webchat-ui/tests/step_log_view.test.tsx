import { expect, test } from "bun:test";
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
  expect(rows[1]).toContain("(docs.example.org/page)");
  expect(rows[1]).toContain("1.6s");
  expect(rows[1]).toContain("Read 120 words");
  expect(rows[3]).toContain("Timed out after 15 s");
  expect(rows[4]).toContain("Not run");
  expect(rows[4]).toContain("(notes.md)");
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
