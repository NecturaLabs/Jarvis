import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { StepLog } from "../src/components/StepLog";
import { compactionFacts, compactionNote } from "../src/lib/operationActivity";
import { readQueue, sameQueue, sendNowAnswer } from "../src/lib/queueView";
import * as runState from "../src/lib/runState";

test("drafts and unmarked deltas never become partial answers", () => {
  for (const type of ["draft", "text"] as const) {
    expect(runState.acceptedText({ type, text: "MARKER" })).toBe("");
  }
  expect(runState.acceptedText({ type: "draft", accepted: true, text: "MARKER" })).toBe("");
  expect(runState.acceptedText({ type: "text", accepted: true, text: "`<think>`" })).toBe("`<think>`");
});

test("typed compact and identical legacy text remain distinct on replay", () => {
  const item = { id: "1", text: "/compact dates" };
  const typed = { ...item, kind: "compact" };
  const queue = readQueue({ items: [typed] });
  expect(queue.items).toEqual([typed]);
  expect(sameQueue(queue, readQueue({ items: [item] }))).toBe(false);
  expect(sendNowAnswer({ interrupted: true, queue })).toEqual({ kind: "interrupted", queue });
});

test("only completed consecutive reads fold and compaction stays a quiet line", () => {
  const read = { action: "read", label: "Reading file", status: "done" as const };
  const html = renderToStaticMarkup(<StepLog steps={[
    { ...read, call: "one.rs" }, { ...read, call: "two.rs" },
    { ...read, status: "failed", call: "missing.rs" },
    { ...read, status: "unconfirmed", call: "pending.rs" },
    compactionNote(9000, 2300, { type: "compacted", summary: "Use UTC" }),
  ]} />);
  expect(html).toContain("2 file reads");
  expect(html).toContain("one.rs");
  expect(html).toContain("two.rs");
  expect(html).toContain("Failed");
  expect(html).toContain("Not confirmed");
  expect(html).toContain('class="step-note"');
  expect(html).not.toContain("Use UTC");
});

test("Web activity uses the existing mark and successful reads use the existing outcome dot", async () => {
  const { RunStatus } = await import("../src/components/StepLog");
  const html = renderToStaticMarkup(<RunStatus live={{ startedAt: Date.now(), queuedPlace: null, modelBusySince: null }}
    stepRunning={false} calls={3} reduceMotion />);
  expect(html).toContain("step-mark");
  expect(html).not.toContain("step-mark-live");
  expect(html).toContain("3 calls");
  const read = { action: "read", label: "Reading file", status: "done" as const };
  const group = renderToStaticMarkup(<StepLog steps={[read, read]} />);
  expect(group).toContain("step-dot");
  expect(group).toContain("Show all");
  expect(group).not.toContain("step-chev");
});

test("the busy composer swaps one button between Stop and Send", async () => {
  const { ComposerAction } = await import("../src/components/ChatView");
  for (const empty of [true, false]) {
    const html = renderToStaticMarkup(<ComposerAction busy empty={empty} label="Send message (queue)"
      onStop={() => {}} onSend={() => {}} />);
    expect(html.match(/<button/g)).toHaveLength(1);
    expect(html).toContain(empty ? "Stop reply" : "Send message (queue)");
    expect(html).not.toContain(empty ? "Send message" : "Stop reply");
    expect(html).toContain(empty ? "lucide-square" : "lucide-arrow-up");
    expect(html).toContain("bg-primary");
    expect(html).not.toContain("bg-destructive");
  }
});

test("the empty idle box has no action and an attachment keeps Send enabled", async () => {
  const { ComposerAction } = await import("../src/components/ChatView");
  const render = (busy: boolean, empty: boolean) => renderToStaticMarkup(
    <ComposerAction busy={busy} empty={empty} label="Send message"
      onStop={() => {}} onSend={() => {}} />,
  );
  expect(render(false, true)).toBe("");
  for (const busy of [false, true]) {
    const upload = render(busy, false);
    expect(upload.match(/<button/g)).toHaveLength(1);
    expect(upload).toContain("Send message");
    expect(upload).not.toContain('disabled=""');
    expect(upload).not.toContain("Stop reply");
    expect(render(busy, true)).not.toContain("Send message");
  }
});

test("compaction diagnostics distinguish failure and omit private summary text", () => {
  const event = { type: "compacted", failed: true, before: 5000, after: 5000, elapsed_ms: 1200, summary: "private" } as const;
  expect(compactionFacts(event)).toBe("Summary failed · ~5000 → ~5000 tokens · 1.2 s");
  expect(compactionNote(5000, 5000, event).label).toContain("failed");
  expect(compactionFacts({ trimmed: true })).toBe("Trim");
});
