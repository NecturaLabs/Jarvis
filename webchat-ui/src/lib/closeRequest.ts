import * as React from "react";

export interface Watcher { onclose: (() => void) | null; destroy: () => void }

/** Watch for the platform's request to close until the returned function is called. */
export function watchCloseRequests(Make: new () => Watcher, close: () => void): () => void {
  let watcher: Watcher | null = null;
  // A watcher answers once. A window that stays open, to ask about unsaved words, listens again.
  const listen = () => {
    watcher = new Make();
    watcher.onclose = () => {
      close();
      if (watcher) listen();
    };
  };
  listen();
  return () => {
    const current = watcher;
    watcher = null;
    current?.destroy();
  };
}

/**
 * Close what is open when the platform asks for it, which on Android is Back. Without it, Back leaves
 * the page behind an open window. Browsers that lack `CloseWatcher` keep their own Back.
 */
export function useCloseRequest(open: boolean, close: () => void) {
  const latest = React.useRef(close);
  React.useLayoutEffect(() => { latest.current = close; });
  React.useEffect(() => {
    const Make = (globalThis as { CloseWatcher?: new () => Watcher }).CloseWatcher;
    if (open && Make) return watchCloseRequests(Make, () => latest.current());
  }, [open]);
}
