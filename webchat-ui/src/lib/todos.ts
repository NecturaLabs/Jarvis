import type { TodoItem } from "@/types";

const MAX_TODOS = 50;
const STATUSES = new Set<TodoItem["status"]>(["pending", "in_progress", "completed"]);

/** The rows of a `todos` event that can be shown: words, a known status, at most a phone's worth. */
export function normalizeTodos(raw: unknown): TodoItem[] {
  if (!Array.isArray(raw)) return [];
  const rows: TodoItem[] = [];
  for (const row of raw) {
    if (rows.length >= MAX_TODOS) break;
    if (typeof row !== "object" || row === null) continue;
    const { content, status, activeForm } = row as Record<string, unknown>;
    if (typeof content !== "string" || !content.trim()) continue;
    if (typeof status !== "string" || !STATUSES.has(status as TodoItem["status"])) continue;
    const form = typeof activeForm === "string" ? activeForm.trim() : "";
    rows.push({
      content: content.trim(),
      status: status as TodoItem["status"],
      ...(form ? { activeForm: form } : {}),
    });
  }
  return rows;
}

export function todoProgress(todos: TodoItem[]): { done: number; total: number } {
  return { done: todos.filter((todo) => todo.status === "completed").length, total: todos.length };
}

/** The task being done: the one in progress, else the first that is not done. */
export function currentTask(todos: TodoItem[]): TodoItem | undefined {
  return todos.find((todo) => todo.status === "in_progress") ?? todos.find((todo) => todo.status !== "completed");
}

/** What the current task reads as while it is done: its `activeForm`, else its words. */
export function taskWords(todo: TodoItem): string {
  return todo.status === "in_progress" && todo.activeForm ? todo.activeForm : todo.content;
}

/**
 * The todo list docked above the message box: the running reply's, while its run goes on. A
 * finished reply keeps its list in the reply instead (`replyTodos`), so it shows in one place.
 */
export function runTodos(messages: readonly { streaming?: boolean; todos?: TodoItem[] }[]): TodoItem[] | undefined {
  const todos = messages.findLast((m) => m.streaming)?.todos;
  return todos?.length ? todos : undefined;
}

/** The todo list shown in a reply: none while it runs, since it is docked then. */
export function replyTodos(message: { streaming?: boolean; todos?: TodoItem[] }): TodoItem[] | undefined {
  return message.streaming ? undefined : message.todos;
}
