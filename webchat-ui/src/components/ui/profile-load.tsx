import * as React from "react";
import { LoadError } from "@/components/ui/load-error";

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
    <LoadError text={error + (stale ? " Showing the last loaded settings." : "")} onRetry={onRetry} />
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
