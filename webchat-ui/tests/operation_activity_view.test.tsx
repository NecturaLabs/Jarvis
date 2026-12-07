import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { OperationActivity } from "../src/components/OperationActivity";
import type { StepItem } from "../src/types";

test("finished activity is collapsed with issues visible and live activity is expanded", () => {
  const rows: StepItem[] = [
    { step_id: 1, label: "Reading a web page", action: "page", status: "done", detail: "docs.example.org" },
    { step_id: 2, label: "Reading a web page", action: "page", status: "failed", detail: "release.example.org" },
  ];
  const finished = renderToStaticMarkup(<OperationActivity steps={rows} live={false} />);
  expect(finished).toContain('aria-expanded="false"');
  expect(finished).toContain("Read 1 page");
  expect(finished).toContain("1 issue");
  expect(finished).not.toContain("release.example.org");
  const live = renderToStaticMarkup(<OperationActivity steps={rows} live />);
  expect(live).toContain('aria-expanded="true"');
  expect(live).toContain("release.example.org");
  expect(live).toContain("Didn’t finish");
});
