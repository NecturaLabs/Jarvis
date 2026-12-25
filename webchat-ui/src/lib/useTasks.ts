import * as React from "react";
import { NO_TASKS, readTasks, type TasksView } from "@/lib/tasks";

const EVERY_MS = 3000;

/**
 * The commands that go on beside the open chat. They are asked for while a reply runs, which may begin one,
 * and as long as one goes on. `onRun` hears of a request that the page does not follow yet: a command that
 * ended began it.
 */
export function useTasks({ api, chat, busy, onRun }: {
  api: (path: string, body?: Record<string, unknown>) => Promise<Response>;
  chat: string | undefined;
  busy: boolean;
  onRun: (chat: string) => void;
}) {
  const [state, setState] = React.useState<{ chat?: string; view: TasksView }>({ view: NO_TASKS });
  const [stopping, setStopping] = React.useState<ReadonlySet<string>>(new Set());
  const view = state.chat === chat ? state.view : NO_TASKS;
  const open = React.useRef(chat);
  open.current = chat;
  const onRunRef = React.useRef(onRun);
  onRunRef.current = onRun;

  const look = React.useCallback(async () => {
    if (!chat) return;
    try {
      const next = readTasks(await (await api(`/api/tasks?chat=${encodeURIComponent(chat)}`)).json());
      if (open.current !== chat) return;
      setState({ chat, view: next });
      setStopping((prev) => (prev.size ? new Set([...prev].filter((id) => next.tasks.some((task) => task.id === id))) : prev));
      if (next.running) onRunRef.current(chat);
    } catch {
      // The next look says it, or the page says elsewhere that the server is gone.
    }
  }, [api, chat]);

  // At once for a chat that was opened, and when its reply is over.
  React.useEffect(() => { void look(); }, [look, busy]);
  const goesOn = busy || view.tasks.length > 0;
  React.useEffect(() => {
    if (!goesOn) return;
    const id = window.setInterval(() => {
      if (!document.hidden) void look();
    }, EVERY_MS);
    return () => window.clearInterval(id);
  }, [goesOn, look]);

  const stop = React.useCallback(async (id: string) => {
    if (!chat) return;
    setStopping((prev) => new Set([...prev, id]));
    try {
      await api("/api/tasks/stop", { chat, id });
    } catch {
      setStopping((prev) => new Set([...prev].filter((one) => one !== id)));
    }
    void look();
  }, [api, chat, look]);

  return { view, stopping, stop };
}
