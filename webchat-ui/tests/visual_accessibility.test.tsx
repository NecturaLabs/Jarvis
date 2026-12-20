import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { ChartCard, parseChartSpec } from "../src/components/ChartCard";
import { FollowUpQueue } from "../src/components/FollowUpQueue";
import { MermaidDiagramCard, parseMermaid } from "../src/components/MermaidDiagram";
import { ReplyContent } from "../src/components/ReplyContent";
import { StepLog } from "../src/components/StepLog";

const bar = JSON.stringify({
  type: "bar", title: "Inventory", labels: ["Apples", "Pears"],
  series: [{ name: "Total", values: [13, -17] }],
});
const mermaid = "flowchart TD\nA --> B";

test("chart and diagram tabs name and control their panels", () => {
  const model = parseMermaid(mermaid)!;
  for (const html of [
    renderToStaticMarkup(<ChartCard spec={parseChartSpec(bar)!} rawSource={bar} />),
    renderToStaticMarkup(<MermaidDiagramCard model={model} rawSource={mermaid} />),
  ]) {
    const selected = html.match(/<button[^>]*role="tab"[^>]*aria-selected="true"[^>]*>/)?.[0] ?? "";
    const tab = selected.match(/\bid="([^"]+)"/)?.[1];
    const panel = selected.match(/aria-controls="([^"]+)"/)?.[1];
    expect(tab).toBeDefined();
    expect(panel).toBeDefined();
    expect(html).toMatch(new RegExp(`role="tabpanel"[^>]*aria-labelledby="${tab}"[^>]*id="${panel}"`));
  }
});

test("chart points are named controls within an accessible chart group", () => {
  const html = renderToStaticMarkup(<ChartCard spec={parseChartSpec(bar)!} rawSource={bar} />);
  expect(html).toMatch(/<svg[^>]*role="group"[^>]*aria-label="Inventory[^"]*"/);
  expect(html).toMatch(/<rect[^>]*role="button"[^>]*aria-label="Apples[^"]*13"/);
});

test("simple bars show signed values as visible SVG text", () => {
  const html = renderToStaticMarkup(<ChartCard spec={parseChartSpec(bar)!} rawSource={bar} />);
  expect(html).toMatch(/<text[^>]*>13<\/text>/);
  expect(html).toMatch(/<text[^>]*>-17<\/text>/);
});

test("the queue heading gives its count with a pause", () => {
  const noop = () => undefined;
  const html = renderToStaticMarkup(
    <FollowUpQueue queue={{ items: [{ id: "q1", text: "Follow up" }], held: true }}
      pendingSteers={[]} busy={false} onSend={noop} onEdit={noop} onRemove={noop} />,
  );
  expect(html).toMatch(/<h2[^>]*aria-label="[^"]+, 1 waiting"/);
});

test("the step control says the argument separately and gives its outcome once", () => {
  const html = renderToStaticMarkup(<StepLog steps={[{
    step_id: 1, action: "search", label: "Searching", name: "Search", status: "done",
    call: "buses", input: "query: buses",
  }]} />);
  expect(html).toMatch(/<summary aria-label="Search, buses, Done">/);
});

test("a reply with skipped Markdown headings has a sequential outline", () => {
  const html = renderToStaticMarkup(
    <ReplyContent content={"Intro\n\n## Main\n\n#### Detail\n\n## Another section"} />,
  );
  expect(html.match(/<h[1-6]\b/g)).toEqual(["<h2", "<h3", "<h2"]);
});
