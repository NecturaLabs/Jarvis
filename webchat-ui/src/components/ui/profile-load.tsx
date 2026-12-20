import * as React from "react";
import { Button } from "@/components/ui/button";

export function ProfileLoadNotice({
  error,
  stale,
  onRetry,
}: {
  error: string;
  stale: boolean;
  onRetry: () => void;
}) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-error-border bg-subtle px-3 py-2.5">
      <p role="alert" className="min-w-0 text-sm text-error-text wrap-anywhere">
        {error}{stale ? " Showing the last loaded settings." : ""}
      </p>
      <Button variant="outline" size="sm" onClick={onRetry} className="pointer-coarse:min-h-10">
        Try again
      </Button>
    </div>
  );
}

export function ProfileLoading({ label, children }: { label: string; children: React.ReactNode }) {
  const [showPlaceholder, setShowPlaceholder] = React.useState(false);
  React.useEffect(() => {
    const timer = window.setTimeout(() => setShowPlaceholder(true), 150);
    return () => window.clearTimeout(timer);
  }, []);
  return (
    <div role="status" aria-label={label} className="min-h-20">
      {showPlaceholder ? <div aria-hidden="true">{children}</div> : null}
    </div>
  );
}
