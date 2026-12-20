import * as React from "react";

/** Remember the row on the list's own history entry, without adding it to the URL. */
export function useListReturn(ready: boolean, folder: string, detail: boolean) {
  const list = React.useRef<HTMLDivElement>(null);
  const remember = (row: HTMLButtonElement) => {
    const pane = list.current;
    if (!pane) return;
    const path = row.dataset.entry;
    const query = pane.querySelector<HTMLInputElement>("input[type=search]")?.value;
    history.replaceState({ ...history.state, listReturn: { path, query, top: pane.scrollTop, folder } }, "");
  };

  React.useLayoutEffect(() => {
    const saved = history.state?.listReturn;
    const pane = list.current;
    if (!ready || detail || !pane || !saved || saved.folder !== folder) return;
    pane.scrollTop = saved.top;
    const row = Array.from(pane.querySelectorAll<HTMLButtonElement>("button[data-entry]"))
      .find(button => button.dataset.entry === saved.path);
    row?.focus({ preventScroll: true });
    const { listReturn: _, ...rest } = history.state;
    history.replaceState(rest, "");
  }, [ready, folder, detail]);

  return { list, remember };
}
