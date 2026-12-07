import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { ActivityRows, OperationActivity } from "../src/components/OperationActivity";
import type { StepItem } from "../src/types";

test("activity displays completed work without surfacing outcome totals on the disclosure", () => {
  const rows: StepItem[] = [
    { step_id: 1, label: "Reading a web page", action: "page", status: "done", detail: "docs.example.org" },
    { step_id: 2, label: "Reading a web page", action: "page", status: "failed", detail: "release.example.org" },
  ];
  const finished = renderToStaticMarkup(<OperationActivity steps={rows} live={false} />);
  expect(finished).toContain('aria-expanded="false"');
  expect(finished).toContain("Read 1 page");
  expect(finished).not.toContain("1 issue");
  expect(finished).not.toContain("release.example.org");
  const live = renderToStaticMarkup(<OperationActivity steps={rows} live />);
  expect(live).toContain('aria-expanded="false"');
  expect(live).not.toContain("release.example.org");
  expect(live).not.toContain("1 issue");
});

test("consecutive reads keep their own rows, targets and outcomes", () => {
  const rendered = renderToStaticMarkup(<ActivityRows steps={[
    { step_id: 1, label: "Reading a file", action: "read", status: "done", detail: "auth.py" },
    { step_id: 2, label: "Reading a file", action: "read", status: "done", detail: "test_auth.py" },
    { step_id: 3, label: "Reading a file", action: "read", status: "blocked", detail: "session.py" },
    { step_id: 4, label: "Reading a web page", action: "page", status: "failed", detail: "api.example.org" },
  ]} />);
  const rows = rendered.match(/<li\b.*?<\/li>/g) ?? [];
  expect(rows).toHaveLength(4);
  expect(rows[0]).toContain(">auth.py</p>");
  expect(rows[0]).not.toContain("test_auth.py");
  expect(rows[1]).toContain(">test_auth.py</p>");
  expect(rows[1]).toContain("Complete");
  expect(rows[1]!.indexOf("Complete")).toBeLessThan(rows[1]!.indexOf("test_auth.py"));
  expect(rows[2]).toContain("Not run");
  expect(rows[3]).toContain("Failed");
  expect(rows[3]!.indexOf("Failed")).toBeLessThan(rows[3]!.indexOf("api.example.org"));
  expect(rows[3]).not.toContain("Complete");
});
