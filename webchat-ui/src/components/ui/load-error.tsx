import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

/** What every page shows when its content did not load: the reason, and a way to try again. */
export function LoadError({ text, onRetry, retrying = false, className }: {
  text: string;
  onRetry: () => void;
  retrying?: boolean;
  className?: string;
}) {
  return (
    <div role="alert" className={cn(
      "flex flex-wrap items-center justify-between gap-x-4 gap-y-2 rounded-xl border border-error-border bg-error-tint py-2 ps-4 pe-2 text-sm text-error-text",
      className,
    )}>
      <p className="m-0 min-w-0 flex-1 basis-48 wrap-anywhere">{text}</p>
      <Button variant="secondary" size="sm" aria-disabled={retrying || undefined} className="aria-disabled:opacity-50" onClick={retrying ? undefined : onRetry}>
        {retrying ? "Trying again…" : "Try again"}
      </Button>
    </div>
  );
}
