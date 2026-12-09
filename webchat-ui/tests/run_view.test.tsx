import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { renderToStaticMarkup } from "react-dom/server";
import { RunStatus, StepLog } from "../src/components/StepLog";
import { TodoList } from "../src/components/TodoList";
import { replyTodos, runTodos } from "../src/lib/todos";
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
    expect(html).toContain("Compacted 118k to 22k tokens");
    expect(html).toContain("Resumed after a restart");
    expect(html.match(/class="step-note"/g)).toHaveLength(2);
  });

  test("hundreds of thoughts are drawn only once the row is opened", () => {
    const thoughts: StepItem[] = Array.from({ length: 80 }, (_, i) => ({
      step_id: 1000 + i, action: "thought", label: "Thinking", status: "done", text: `idea number ${i}`, seconds: 1,
    }));
    const html = renderToStaticMarkup(<StepLog steps={thoughts} />);
    expect(html).toContain("Thought for 1m 20s");
    expect(html).not.toContain("idea number 3");
    // A few thoughts are drawn at once, as they always were.
    expect(renderToStaticMarkup(<StepLog steps={thoughts.slice(0, 3)} />)).toContain("idea number 2");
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

  test("a short run says it is thinking, and stays quiet while a step runs", () => {
    const fresh = live({ startedAt: Date.now() });
    expect(renderToStaticMarkup(<RunStatus live={fresh} stepRunning={false} />)).toContain("Thinking…");
    expect(renderToStaticMarkup(<RunStatus live={fresh} stepRunning />)).toBe("");
  });

  test("while it compacts, it says so, even while a step runs in a short run", () => {
    const fresh = live({ startedAt: Date.now(), compacting: "Compacting the run's notes" });
    const html = renderToStaticMarkup(<RunStatus live={fresh} stepRunning />);
    expect(html).toContain('role="status"');
    expect(html).toContain("Compacting the run&#x27;s notes…");
    expect(renderToStaticMarkup(<RunStatus live={live({ compacting: "Compacting the conversation" })} stepRunning={false} />))
      .toContain('aria-hidden="true">42 min</span>');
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

  test("says how far it has got and what is being done, in one line", () => {
    const html = renderToStaticMarkup(<TodoList todos={todos} />);
    expect(html).toContain("1 of 3 done");
    expect(html).toContain('<span class="todo-now" dir="auto">Writing the fix</span>');
  });

  test("marks the current task, strikes the done ones through in the stylesheet, and tells a screen reader each state", () => {
    const html = renderToStaticMarkup(<TodoList todos={todos} />);
    expect(html).toContain('data-status="in_progress" aria-current="step"');
    expect(html).toContain('data-status="completed"');
    expect(html).toContain(", done");
    expect(html).toContain(", in progress");
    expect(html).toContain(", to do");
    const css = readFileSync(new URL("../src/index.css", import.meta.url), "utf8");
    expect(css).toMatch(/\.todo-list li\[data-status="completed"\] \.todo-text[^}]*line-through/);
  });

  test("a running reply's list is docked above the message box, and back in the reply once it ends", () => {
    const running = { streaming: true, todos };
    const finished = { streaming: false, todos };
    expect(runTodos([finished, running])).toBe(todos);
    expect(replyTodos(running)).toBeUndefined();
    expect(runTodos([finished])).toBeUndefined();
    expect(replyTodos(finished)).toBe(todos);
    expect(runTodos([{ streaming: true, todos: [] }])).toBeUndefined();
    const html = renderToStaticMarkup(<TodoList todos={todos} live docked />);
    expect(html).toContain('class="todo-list todo-dock"');
    expect(html).toContain(" open=");
  });

  test("an empty list shows nothing", () => {
    expect(renderToStaticMarkup(<TodoList todos={[]} />)).toBe("");
  });
});
