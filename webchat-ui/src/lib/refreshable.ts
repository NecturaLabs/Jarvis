import * as React from "react";

/* What each page last showed. A page opened again shows it at once and loads afresh behind it. */
let shown = new Map<string, unknown>();

/** Another account signed in, or this one signed out: nothing it saw stays. A page still open for the
    old account goes on writing to the old map, which nothing reads again. */
export const forgetPages = () => { shown = new Map(); };

/** What the page last showed, if anything, and a way to keep what it shows now. */
export function useLastShown<T>(page: string) {
  const [pages] = React.useState(() => shown);
  const [last] = React.useState(() => pages.get(page) as T | undefined);
  const keep = React.useCallback((value: T) => { pages.set(page, value); }, [pages, page]);
  return { last, keep };
}

export function useRefreshable<T>(load: (signal: AbortSignal) => Promise<T>, fallback: string, page: string) {
  const { last, keep } = useLastShown<T>(page);
  const [data, setData] = React.useState<T | null>(last ?? null);
  const [updatedAt, setUpdatedAt] = React.useState<number | null>(null);
  const [loading, setLoading] = React.useState(true);
  const [error, setError] = React.useState("");
  const request = React.useRef<AbortController | null>(null);

  const show = React.useCallback((value: T) => {
    keep(value);
    setData(value);
    setUpdatedAt(Date.now());
    setError("");
  }, [keep]);

  /** Show what a change answered with. A load still on its way began before the change, so it is dropped. */
  const replace = React.useCallback((value: T) => {
    request.current?.abort();
    setLoading(false);
    show(value);
  }, [show]);

  const reload = React.useCallback(async () => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setLoading(true);
    setError("");
    try {
      const value = await load(controller.signal);
      if (!controller.signal.aborted) show(value);
    } catch (err) {
      if (!controller.signal.aborted) setError(err instanceof Error ? err.message : fallback);
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }, [fallback, load, show]);

  React.useEffect(() => {
    void reload();
    return () => request.current?.abort();
  }, [reload]);

  return { data, updatedAt, loading, error, reload, replace };
}

export function useVisibleClock(): number {
  const [now, setNow] = React.useState(() => Date.now() / 1000);
  React.useEffect(() => {
    let timer: number | undefined;
    const tick = () => setNow(Date.now() / 1000);
    const onVisibilityChange = () => {
      window.clearInterval(timer);
      if (!document.hidden) {
        tick();
        timer = window.setInterval(tick, 60_000);
      }
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    onVisibilityChange();
    return () => {
      document.removeEventListener("visibilitychange", onVisibilityChange);
      window.clearInterval(timer);
    };
  }, []);
  return now;
}

const RETURN_AFTER_MS = 15_000;

/** Load a page again when its tab is shown after a while away, so nobody has to press refresh. */
export function useReloadOnReturn(reload: () => void) {
  const latest = React.useRef(reload);
  React.useLayoutEffect(() => { latest.current = reload; });
  React.useEffect(() => {
    let left = 0;
    const onChange = () => {
      if (document.hidden) left = Date.now();
      else if (left && Date.now() - left >= RETURN_AFTER_MS) latest.current();
    };
    document.addEventListener("visibilitychange", onChange);
    return () => document.removeEventListener("visibilitychange", onChange);
  }, []);
}
