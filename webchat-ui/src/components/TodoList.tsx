import * as React from "react";
import { Check, ChevronRight } from "lucide-react";
import { currentTask, taskWords, todoProgress } from "@/lib/todos";
import { cn } from "@/lib/utils";
import { BidiText } from "@/components/BidiText";
import type { TodoItem } from "@/types";

/** Lists the reader folded or opened by hand, until the page is reloaded. */
const chosen = new Map<string, boolean>();

/** How much of the list is done, as a ring. The words beside it say the same. */
function Progress({ share }: { share: number }) {
  const around = 2 * Math.PI * 6;
  return (
    <svg viewBox="0 0 16 16" className="todo-ring" aria-hidden="true">
      <circle cx="8" cy="8" r="6" />
      {share > 0 ? <circle cx="8" cy="8" r="6" data-done={share === 1 || undefined} strokeDasharray={`${share * around} ${around}`} transform="rotate(-90 8 8)" /> : null}
    </svg>
  );
}

/**
 * The run's todo list. Folded, one line has the task in hand and how many are done. Open, every task
 * has its mark: a check, a filled dot for the one being done, an empty ring for what is left. The marks
 * are round because they tell a state and cannot be ticked.
 *
 * Docked, it is a tray on the message box, in view wherever the reader scrolled. It starts open while
 * the run works on a screen with room for it, and as its one line elsewhere. When the run ends with
 * tasks left, nothing is being done any more, and the list says so.
 */
export function TodoList({ todos, live = false, docked = false, id }: {
  todos: TodoItem[]; live?: boolean; docked?: boolean; id?: string;
}) {
  const list = React.useRef<HTMLOListElement>(null);
  const now = currentTask(todos);
  const at = now ? todos.indexOf(now) : -1;
  // The list scrolls inside itself, never the page, to keep the task in hand in view.
  const showCurrent = React.useCallback(() => {
    const row = list.current?.children[at] as HTMLElement | undefined;
    if (docked && row && list.current) list.current.scrollTop = row.offsetTop - list.current.offsetTop - row.offsetHeight;
  }, [docked, at]);
  React.useEffect(showCurrent, [showCurrent]);
  if (!todos.length) return null;
  const { done, total } = todoProgress(todos);
  const roomy = !docked || typeof matchMedia !== "function" || matchMedia("(min-width: 48rem) and (min-height: 37.5rem)").matches;
  return (
    <details className={cn("todo-list", docked && "todo-dock")} aria-label={docked ? "Todo list" : undefined}
      open={(id ? chosen.get(id) : undefined) ?? (roomy && live)}
      onToggle={(event) => { if (event.currentTarget.open) showCurrent(); }}>
      {/* A press only: the list's own toggle event also fires when it is drawn open or folds as it ends. */}
      <summary onClick={(event) => { if (id) chosen.set(id, !(event.currentTarget.parentElement as HTMLDetailsElement).open); }}>
        <Progress share={done / total} />
        <span className="todo-now">{!now ? "All done" : live ? <bdi><BidiText text={taskWords(now)} /></bdi> : <><span>Unfinished:</span> <bdi><BidiText text={now.content} /></bdi></>}</span>
        <span className="todo-name">Tasks</span>
        <span className="todo-count">{done} of {total}<span className="sr-only"> done</span></span>
        <ChevronRight className="step-chev" aria-hidden="true" />
      </summary>
      <ol ref={list} aria-label="Todo list" dir="auto">
        {todos.map((todo, i) => {
          const doing = live && todo.status === "in_progress";
          return (
            <li key={`${i}-${todo.content}`} data-status={doing || todo.status === "completed" ? todo.status : "pending"} aria-current={doing ? "step" : undefined}>
              <span className="todo-mark" aria-hidden="true">{todo.status === "completed" ? <Check /> : null}</span>
              <span className="todo-text"><BidiText text={doing ? taskWords(todo) : todo.content} /></span>
              <span className="sr-only">{todo.status === "completed" ? ", done" : doing ? ", in progress" : ", to do"}</span>
            </li>
          );
        })}
      </ol>
    </details>
  );
}
