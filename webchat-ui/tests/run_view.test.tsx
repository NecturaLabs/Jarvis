import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { renderToStaticMarkup } from "react-dom/server";
import { RunStatus, StepLog } from "../src/components/StepLog";
import { TodoList } from "../src/components/TodoList";
import { pinnedTodos } from "../src/lib/todos";
import { compactionNote, resumedNote } from "../src/lib/operationActivity";
import { GROUP_STEPS, RECENT_STEPS } from "../src/lib/stepFolding";
import type { StepItem, TodoItem } from "../src/types";

const calls = (count: number): StepItem[] => Array.from({ length: count }, (_, i) => ({
  step_id: i + 1, action: "read", label: `Reading file ${i + 1}`, name: "Read", call: `f${i + 1}.txt`, status: "done",
}));
const rows = (html: string) => html.match(/<li\b[\s\S]*?<\/li>/g) ?? [];

describe("a long step log", () => {
  test("a short run shows every step, as before", () => {
    const html = renderToStaticMarkup(<StepLog steps={calls(RECENT_STEPS)} />);
    expect(rows(html)).toHaveLength(RECENT_STEPS);
    expect(html).not.toContain("earlier step");
  });

  test("hundreds of steps leave older ones in closed groups that draw none of their rows", () => {
    const html = renderToStaticMarkup(<StepLog steps={calls(500)} />);
    expect(html).toContain(`${GROUP_STEPS} earlier steps`);
    expect(html).toContain("<details");
    // Only what is in view is drawn: the newest steps and one line for each folded group.
    expect(html).not.toContain("f1.txt");
    expect(html).toContain("f500.txt");
    expect(rows(html).length).toBeLessThan(RECENT_STEPS + GROUP_STEPS + Math.ceil(500 / GROUP_STEPS));
  });

  test("a group says which steps it holds when there are several", () => {
    const html = renderToStaticMarkup(<StepLog steps={calls(300)} />);
    expect(html).toContain("steps 1–40");
    expect(html).toContain("steps 81–120");
  });

  test("the log's own lines read as lines, not steps", () => {
    const html = renderToStaticMarkup(<StepLog steps={[...calls(2), compactionNote(118_000, 22_000), resumedNote()]} />);
    expect(html).toContain("Compacted 118,000 to 22,000 tokens");
    expect(html).toContain("Resumed after a restart");
    expect(html.match(/class="step-note"/g)).toHaveLength(2);
  });

  test("thought-only runs leave no log, regardless of length", () => {
    const thoughts: StepItem[] = Array.from({ length: 80 }, (_, i) => ({
      step_id: 1000 + i, action: "thought", label: "Thinking", status: "done", text: `idea number ${i}`, seconds: 1,
    }));
    const html = renderToStaticMarkup(<StepLog steps={thoughts} />);
    expect(html).toBe("");
    expect(html).not.toContain("idea number 3");
    expect(renderToStaticMarkup(<StepLog steps={thoughts.slice(0, 3)} />)).toBe("");
  });
});

describe("the working line", () => {
  const live = (over: Partial<Parameters<typeof RunStatus>[0]["live"]> = {}) => ({
    startedAt: Date.now() - 42 * 60_000, queuedPlace: null, modelBusySince: null, ...over,
  });

  test("a long run says it is working and for how long", () => {
    const html = renderToStaticMarkup(<RunStatus live={live()} stepRunning={false} />);
    expect(html).toContain('role="status"');
    expect(html).toContain("Working");
    expect(html).toContain('aria-hidden="true">42 min</span>');
    expect(html).not.toContain("model busy");
  });

  test("a long run shows the line even while a step runs", () => {
    expect(renderToStaticMarkup(<RunStatus live={live()} stepRunning />)).toContain("Working");
  });

  test("a short run stays visible while a step runs", () => {
    const fresh = live({ startedAt: Date.now() });
    expect(renderToStaticMarkup(<RunStatus live={fresh} stepRunning={false} />)).toContain("Thinking…");
    expect(renderToStaticMarkup(<RunStatus live={fresh} stepRunning />)).toContain("Running a tool");
  });

  test("while it compacts, it says so, even while a step runs in a short run", () => {
    const fresh = live({ startedAt: Date.now(), compacting: "Compacting the run's notes" });
    const html = renderToStaticMarkup(<RunStatus live={fresh} stepRunning />);
    expect(html).toContain('role="status"');
    expect(html).toContain("Compacting the run&#x27;s notes…");
    expect(renderToStaticMarkup(<RunStatus live={live({ compacting: "Compacting the conversation" })} stepRunning={false} />))
      .toContain('aria-hidden="true">42 min</span>');
  });

  test("while the model loads, it does not say that it thinks", () => {
    const html = renderToStaticMarkup(<RunStatus live={live({ startedAt: Date.now(), starting: true })} stepRunning={false} />);
    expect(html).toContain("Waiting for the model to start…");
    expect(html).not.toContain("Thinking");
  });

  test("in line, it says what the request waits for", () => {
    const html = renderToStaticMarkup(<RunStatus live={live({ queuedPlace: 1 })} stepRunning={false} />);
    expect(html).toContain("Waiting for the model: Jarvis is finishing a step for someone else");
    expect(html).not.toContain("ahead");
    expect(html).not.toContain("behind");
  });

  test("with several ahead, it says each waits one step", () => {
    const html = renderToStaticMarkup(<RunStatus live={live({ queuedPlace: 4 })} stepRunning={false} />);
    expect(html).toContain("3 requests ahead, each waits one step");
  });

  test("a model busy for more than a moment is noted, and a short wait is not", () => {
    const long = renderToStaticMarkup(<RunStatus live={live({ modelBusySince: Date.now() - 5000 })} stepRunning />);
    expect(long).toContain("Working (model busy, a moment)");
    const brief = renderToStaticMarkup(<RunStatus live={live({ modelBusySince: Date.now() - 300 })} stepRunning />);
    expect(brief).not.toContain("model busy");
  });
});

describe("the todo list", () => {
  const todos: TodoItem[] = [
    { content: "Read the code", status: "completed" },
    { content: "Write the fix", status: "in_progress", activeForm: "Writing the fix" },
    { content: "Run the tests", status: "pending" },
  ];

  const line = (html: string) => html.match(/<span class="todo-now">(.*?)<\/span><span class="todo-name">/)?.[1];

  test("says how far it has got and what is being done, in one line", () => {
    const html = renderToStaticMarkup(<TodoList todos={todos} live />);
    expect(html).toContain('1 of 3<span class="sr-only"> done</span>');
    expect(line(html)).toBe("<bdi>Writing the fix</bdi>");
  });

  test("marks the current task and tells a screen reader each state", () => {
    const html = renderToStaticMarkup(<TodoList todos={todos} live />);
    expect(html).toContain('data-status="in_progress" aria-current="step"');
    expect(html).toContain('data-status="completed"');
    expect(html).toContain(", done");
    expect(html).toContain(", in progress");
    expect(html).toContain(", to do");
  });

  test("a run that ended with tasks left shows none of them as being done", () => {
    const html = renderToStaticMarkup(<TodoList todos={todos} />);
    expect(line(html)).toBe("<span>Unfinished:</span> <bdi>Write the fix</bdi>");
    expect(html).not.toContain("Writing the fix");
    expect(html).not.toContain("in_progress");
    expect(html).not.toContain("aria-current");
    expect(html).not.toContain(", in progress");
    expect(line(renderToStaticMarkup(<TodoList todos={[todos[0]]} />))).toBe("All done");
  });

  test("the list is docked above the message box while the reply runs and after it ends", () => {
    const running = { streaming: true, todos };
    const finished = { streaming: false, todos };
    expect(pinnedTodos([finished, running])).toBe(running);
    expect(pinnedTodos([finished])).toBe(finished);
    expect(pinnedTodos([{ streaming: true, todos: [] }])).toBeUndefined();
    const html = renderToStaticMarkup(<TodoList todos={todos} live docked />);
    expect(html).toContain('class="todo-list todo-dock"');
    expect(html).toContain(" open=");
  });

  test("an empty list shows nothing", () => {
    expect(renderToStaticMarkup(<TodoList todos={[]} />)).toBe("");
  });
});
