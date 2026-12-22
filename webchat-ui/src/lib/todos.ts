import { todo_status } from "@contracts/choices.json";
import { todo as limits } from "@contracts/limits.json";
import { valuesOf } from "@/lib/choices";
import type { TodoItem } from "@/types";

const STATUSES = new Set<TodoItem["status"]>(valuesOf(todo_status));

/** The rows of a `todos` event that can be shown: words, a known status, at most a phone's worth. */
export function normalizeTodos(raw: unknown): TodoItem[] {
  if (!Array.isArray(raw)) return [];
  const rows: TodoItem[] = [];
  for (const row of raw) {
    if (rows.length >= limits.items) break;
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

type Turn = { id?: string; role?: string; streaming?: boolean; todos?: TodoItem[] };

/**
 * Names a message's list across a reload: the request it answers, or its place in its own chat. The
 * page numbers saved messages from 0 in every chat, so the place alone would name another chat's too.
 */
export function todoListKey(message: { id: string; request?: string }, chatId?: string): string {
  return message.request ?? (message.id.startsWith("a-") ? message.id.slice(2) : `${chatId}:${message.id}`);
}

/**
 * The message whose todo list is pinned above the message box: the newest list of the chat, so the
 * plan is in view wherever the reader scrolled. A finished list goes once another message is sent. A
 * list Jarvis cleared is an empty one, and no older list takes its place.
 */
export function pinnedTodos<T extends Turn>(messages: readonly T[]): T | undefined {
  const at = messages.findLastIndex((m) => m.todos);
  if (!messages[at]?.todos?.length) return undefined;
  const { done, total } = todoProgress(messages[at].todos ?? []);
  const answered = messages.slice(at + 1).some((m) => m.role === "user");
  return done === total && answered ? undefined : messages[at];
}
