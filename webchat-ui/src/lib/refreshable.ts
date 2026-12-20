import * as React from "react";

export function useRefreshable<T>(load: (signal: AbortSignal) => Promise<T>, fallback: string) {
  const [data, setData] = React.useState<T | null>(null);
  const [updatedAt, setUpdatedAt] = React.useState<number | null>(null);
  const [loading, setLoading] = React.useState(true);
  const [error, setError] = React.useState("");
  const request = React.useRef<AbortController | null>(null);

  const replace = React.useCallback((value: T) => {
    setData(value);
    setUpdatedAt(Date.now());
    setError("");
  }, []);

  const reload = React.useCallback(async () => {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setLoading(true);
    setError("");
    try {
      const value = await load(controller.signal);
      if (!controller.signal.aborted) replace(value);
    } catch (err) {
      if (!controller.signal.aborted) setError(err instanceof Error ? err.message : fallback);
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }, [fallback, load, replace]);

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
