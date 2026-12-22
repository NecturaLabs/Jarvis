import * as React from "react";
import { LoaderCircle } from "lucide-react";
import { cn } from "@/lib/utils";

/* The first screen waits in the same place as the page it turns into, so the page's own line is there at
   once: fading in again would blink between the two. */
let booting = false;
/** Whether this takes over from the first screen's own waiting line. */
export const useContinues = () => React.useState(booting)[0];
export function useBooting() {
  React.useLayoutEffect(() => {
    booting = true;
    return () => { booting = false; };
  }, []);
}

/** Said while something loads for the first time. A short wait shows nothing at all.
    `page` holds it in one place on the page, whatever stands above it; without it, it takes a line where it is. */
export function PageLoading({ label, page = false, className }: { label: string; page?: boolean; className?: string }) {
  const continues = useContinues();
  return (
    <div role="status" className={cn("page-loading", className)} data-page={page || undefined} data-continues={continues || undefined}>
      <LoaderCircle className="step-spinner" aria-hidden="true" />
      <span>{label}</span>
    </div>
  );
}
