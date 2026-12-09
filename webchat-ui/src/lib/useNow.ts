import * as React from "react";
import { tickDelay } from "@/lib/tick";

/** The time now (ms), redrawn at the pace a clock counting up from `startedAt` (ms) needs. */
export function useNow(startedAt: number | undefined): number {
  const [now, setNow] = React.useState(() => Date.now());
  React.useEffect(() => {
    if (startedAt === undefined) return;
    let timer = 0;
    const tick = () => {
      const at = Date.now();
      setNow(at);
      timer = window.setTimeout(tick, tickDelay((at - startedAt) / 1000));
    };
    setNow(Date.now());
    timer = window.setTimeout(tick, tickDelay((Date.now() - startedAt) / 1000));
    return () => window.clearTimeout(timer);
  }, [startedAt]);
  return now;
}
