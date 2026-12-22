import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { serviceLabel, ContextDisclosure } from "../src/components/StatusDetails";

test("availability separates queue, capacity, model start and lost service", () => {
  const model = {reachable:true, state:"ready"};
  const line = {slots:2, running:1, waiting:0};
  expect(serviceLabel({model, line})).toBe("Available");
  expect(serviceLabel({model, line:{...line, running:2}})).toBe("At capacity");
  expect(serviceLabel({model, line:{...line, waiting:1}})).toBe("Queueing");
  expect(serviceLabel({model:{...model,state:"loading"}, line})).toBe("Starting");
  expect(serviceLabel({model:{...model,reachable:false}, line})).toBe("Unavailable");
  expect(serviceLabel(null)).toBe("Offline");
});

test("context shows its estimate, exact counts and remaining tokens without negative space", () => {
  const html = renderToStaticMarkup(<ContextDisclosure state={{used: 102,window:100,estimated:true,turns:2}}
    busy={false} onNewChat={() => {}} onCompact={() => {}} />);
  expect(html).toContain("100%");
  expect(html).toContain("Estimated");
  expect(html).toContain("Remaining");
  expect(html).toContain("Remaining</dt><dd>0 tokens</dd>");
  expect(html.replace(/<[^>]+>/g, "")).not.toContain("-2");
});

test("an unloaded model cannot answer even if the server responds", () => {
  expect(serviceLabel({ model: { reachable: true, state: "unloaded" },
    line: { running: 0, waiting: 0, slots: 2 } })).toBe("Unavailable");
});

test("the context window pairs manual compaction with New chat", () => {
  for (const busy of [true, false]) {
    const html = renderToStaticMarkup(<ContextDisclosure
      state={{ used: 3600, window: 10000, estimated: false, turns: 2 }}
      busy={busy} onNewChat={() => {}} onCompact={() => {}} />);
    expect(html).toContain(busy ? "Interrupt and compact" : ">Compact<");
    expect(html).toContain("New chat");
    expect(html.match(/<button[^>]*border-border-strong[^>]*bg-subtle[^>]*>/g)).toHaveLength(2);
    expect(html).not.toContain("<details");
  }
});
