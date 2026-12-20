import { Button } from "@/components/ui/button";

import { useWorkspaceTime } from "@/lib/sentTime";

export function RefreshControls({
  loading,
  updatedAt,
  reload,
  disabled = false,
  error,
}: {
  loading: boolean;
  updatedAt: number | null;
  reload: () => void;
  disabled?: boolean;
  error: string;
}) {
  const timeFormat = useWorkspaceTime();
  return (
    <div className="grid gap-1.5">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <Button variant="outline" size="sm" disabled={disabled || loading}
          onClick={reload} className="pointer-coarse:min-h-10">
          {loading ? "Refreshing…" : error ? "Try again" : "Refresh"}
        </Button>
        {updatedAt !== null ? (
          <span className="text-xs text-muted-foreground">
            {error ? "Last loaded " : "Updated "}
            <time dateTime={new Date(updatedAt).toISOString()}>{timeFormat.format(updatedAt)}</time>
          </span>
        ) : null}
      </div>
      {error ? <p role="alert" className="text-sm text-error-text wrap-anywhere">{error}</p> : null}
    </div>
  );
}
