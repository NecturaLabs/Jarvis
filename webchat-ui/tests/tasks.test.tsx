import { describe, expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { BackgroundTasks } from "../src/components/BackgroundTasks";
import { FollowUpQueue } from "../src/components/FollowUpQueue";
import { NO_TASKS, commandLine, readTasks } from "../src/lib/tasks";
import { readQueue } from "../src/lib/queueView";

const task = { id: "b1", command: "make\n  all", line: "Compiling core", seconds: 75 };

describe("the commands that go on beside a chat", () => {
  test("are read as the server says them, and anything else is none", () => {
    expect(readTasks({ tasks: [task], cut_tasks: [{ id: "b0", command: "sleep 9" }], running: true })).toEqual({
      tasks: [task], cut: [{ id: "b0", command: "sleep 9", line: "", seconds: 0 }], running: true,
    });
    for (const raw of [undefined, null, 3, [], { tasks: "x" }, { tasks: [{ id: 1, command: "x" }] }]) expect(readTasks(raw)).toEqual(NO_TASKS);
    expect(commandLine(task.command)).toBe("make all");
  });

  test("are listed with their newest line and a stop button, and take no room when there are none", () => {
    const draw = (view = NO_TASKS, stopping = new Set<string>()) =>
      renderToStaticMarkup(<BackgroundTasks view={view} stopping={stopping} onStop={() => undefined} />);
    expect(draw()).toBe("");
    const html = draw({ ...NO_TASKS, tasks: [task] });
    expect(html).toContain("make all");
    expect(html).toContain("Compiling core");
    expect(html).toContain('aria-label="Stop command: make all"');
    expect(draw({ ...NO_TASKS, tasks: [task] }, new Set(["b1"]))).toContain("disabled");
    const cut = draw({ ...NO_TASKS, cut: [task] });
    expect(cut).toContain("Ended early");
    expect(cut).not.toContain("<button");
  });

  test("news that wait for their turn are no message of the user's to edit or remove", () => {
    const queue = readQueue({ items: [{ id: "a", text: "Background command b1 ended", kind: "woken" }], held: true });
    expect(queue.items[0]!.kind).toBe("woken");
    const html = renderToStaticMarkup(
      <FollowUpQueue queue={queue} pendingSteers={[]} busy={false} onSend={() => undefined} onEdit={() => undefined} onRemove={() => undefined} />,
    );
    expect(html).toContain("Send now");
    expect(html).not.toContain('data-queue-action="edit"');
    expect(html).not.toContain('data-queue-action="remove"');
  });
});
