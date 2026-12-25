import { Square, SquareTerminal } from "@/lib/icons";
import { commandLine, type TasksView } from "@/lib/tasks";
import { elapsedWords } from "@/lib/runWords";

/** The commands that go on beside the open chat, each with its newest line and a way to end it. */
export function BackgroundTasks({ view, stopping, onStop }: {
  view: TasksView;
  /** Those that were asked to end and have not yet. */
  stopping: ReadonlySet<string>;
  onStop: (id: string) => void;
}) {
  if (!view.tasks.length && !view.cut.length) return null;
  return (
    <section aria-label="Background commands"
      className="mb-2 w-full max-h-[24dvh] overflow-y-auto overscroll-contain rounded-xl fill border border-transparent bg-subtle text-xs">
      <h2 className="m-0 px-3 pb-1 pt-2 text-xs font-semibold text-muted-foreground">
        Running in the background
        {view.tasks.length ? <span className="ms-1.5 font-normal tabular-nums">{view.tasks.length}</span> : null}
      </h2>
      <ul className="m-0 list-none p-0">
        {view.tasks.map((task) => {
          const name = commandLine(task.command);
          return (
            <li key={task.id} className="flex items-start gap-2 border-t border-border px-3 py-1.5 first:border-t-0">
              <SquareTerminal className="mt-1 size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
              <div className="min-w-0 flex-1">
                <div className="flex min-h-6 items-center gap-2">
                  <code title={name} className="min-w-0 truncate font-mono text-foreground">{name}</code>
                  <span aria-hidden="true" className="shrink-0 whitespace-nowrap tabular-nums text-muted-foreground">
                    {elapsedWords(task.seconds)}
                  </span>
                </div>
                {task.line ? <p title={task.line} className="m-0 truncate font-mono text-muted-foreground">{task.line}</p> : null}
              </div>
              <button type="button" disabled={stopping.has(task.id)} onClick={() => onStop(task.id)}
                aria-label={`Stop command: ${name}`}
                className="queue-action hit-expand-sm inline-flex min-h-7 shrink-0 items-center gap-1 rounded-md px-2 font-semibold text-muted-foreground transition-colors hover:bg-hover hover:text-foreground disabled:opacity-50">
                <Square className="size-3" aria-hidden="true" />
                <span>{stopping.has(task.id) ? "Stopping…" : "Stop"}</span>
              </button>
            </li>
          );
        })}
        {view.cut.map((task) => (
          <li key={`cut-${task.id}`} className="flex items-center gap-2 border-t border-border px-3 py-1.5 text-muted-foreground first:border-t-0">
            <SquareTerminal className="size-3.5 shrink-0" aria-hidden="true" />
            <code title={commandLine(task.command)} className="min-w-0 truncate font-mono">{commandLine(task.command)}</code>
            <span className="shrink-0">Ended early</span>
          </li>
        ))}
      </ul>
    </section>
  );
}
