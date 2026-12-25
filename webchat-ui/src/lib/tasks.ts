import type { BackgroundTask } from "@/types";

/** What goes on beside a chat, as `/api/tasks` says it. */
export interface TasksView {
  tasks: BackgroundTask[];
  /** Ended by a restart. Jarvis hears of them with the next request. */
  cut: BackgroundTask[];
  /** Whether a request of the chat runs. */
  running: boolean;
}

export const NO_TASKS: TasksView = { tasks: [], cut: [], running: false };

function isRecord(raw: unknown): raw is Record<string, unknown> {
  return typeof raw === "object" && raw !== null && !Array.isArray(raw);
}

function readList(raw: unknown): BackgroundTask[] {
  if (!Array.isArray(raw)) return [];
  return raw.flatMap((task) => (isRecord(task) && typeof task.id === "string" && typeof task.command === "string"
    ? [{
        id: task.id,
        command: task.command,
        line: typeof task.line === "string" ? task.line : "",
        seconds: typeof task.seconds === "number" ? task.seconds : 0,
      }]
    : []));
}

/** Read what the server said; anything else is nothing. */
export function readTasks(raw: unknown): TasksView {
  if (!isRecord(raw)) return NO_TASKS;
  return { tasks: readList(raw.tasks), cut: readList(raw.cut_tasks), running: raw.running === true };
}

/** A command in one line, as a row shows it. */
export function commandLine(command: string): string {
  return command.trim().split(/\s*\n\s*/u).join(" ");
}
