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
