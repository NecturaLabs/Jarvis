import { Check, ChevronRight } from "lucide-react";
import { currentTask, taskWords, todoProgress } from "@/lib/todos";
import { cn } from "@/lib/utils";
import type { TodoItem } from "@/types";

/**
 * The run's todo list as a compact checklist: the task being done is marked and reads as its
 * active form, done tasks are struck through. Folded, one line says how far it has got and what
 * is being done now, so it stays small on a phone.
 */
export function TodoList({ todos, live = false }: { todos: TodoItem[]; live?: boolean }) {
  if (!todos.length) return null;
  const { done, total } = todoProgress(todos);
  const now = currentTask(todos);
  return (
    <details className="todo-list" open={live || done < total}>
      <summary>
        <ChevronRight className="step-chev" aria-hidden="true" />
        <span className="todo-count">{done} of {total} done</span>
        {now ? <span className="todo-now" dir="auto">{taskWords(now)}</span> : null}
      </summary>
      <ol aria-label="Todo list">
        {todos.map((todo, i) => (
          <li key={`${i}-${todo.content}`} data-status={todo.status} aria-current={todo.status === "in_progress" ? "step" : undefined}>
            <span className={cn("todo-box")} aria-hidden="true">
              {todo.status === "completed" ? <Check className="size-3" /> : null}
            </span>
            <span className="todo-text" dir="auto">{taskWords(todo)}</span>
            <span className="sr-only">
              {todo.status === "completed" ? ", done" : todo.status === "in_progress" ? ", in progress" : ", to do"}
            </span>
          </li>
        ))}
      </ol>
    </details>
  );
}
