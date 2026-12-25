import { describe } from "@/components/FileBrowser";
import { X } from "@/lib/icons";
import { formatBytes } from "@/lib/api";
import { fileName } from "@/lib/attachments";
import { cn } from "@/lib/utils";
import type { PendingFile } from "@/types";

function FileIcon({ name, className }: { name: string; className: string }) {
  const { icon: Icon } = describe({ kind: "file", name, path: name, size: 0 });
  return <Icon className={className} aria-hidden="true" />;
}

/** How far a file has got, in words. */
export function uploadState({ size, sent, id, error }: Pick<PendingFile, "size" | "sent" | "id" | "error">): string {
  if (error) return error;
  if (id) return formatBytes(size);
  if (sent >= 1) return "Checking…";
  return sent > 0 ? `${Math.floor(sent * 100)}% of ${formatBytes(size)}` : `Waiting · ${formatBytes(size)}`;
}

/** Files on their way to the workspace, or there and not sent yet. */
export function PendingFiles({ files, label, removes = "Remove", onRemove, onRetry, className }: {
  files: PendingFile[];
  label: string;
  /** What the cross does to a file that is there. */
  removes?: string;
  onRemove: (localId: string) => void;
  onRetry: (localId: string) => void;
  className?: string;
}) {
  const left = files.filter((file) => !file.id && !file.error).length;
  return (
    <>
      <p role="status" className="sr-only">
        {left ? `Uploading ${left === 1 ? "a file" : `${left} files`}` : files.some((file) => file.id) ? "Upload finished" : ""}
      </p>
      {files.length ? (
        <ul dir="ltr" aria-label={label} className={cn("m-0 flex list-none flex-wrap gap-2 p-0", className)}>
          {files.map((file) => {
            const moves = !file.id && !file.error;
            const action = moves ? "Cancel" : removes;
            return (
              <li key={file.localId} className={cn(
                "grid min-w-0 max-w-full grid-cols-[1.25rem_minmax(0,1fr)_auto] items-center gap-x-2.5 rounded-xl fill border border-transparent bg-subtle py-1.5 pe-1 ps-3",
                file.error || file.note ? "w-full" : "w-64 max-sm:w-full",
              )}>
                <FileIcon name={file.name} className="size-5 text-muted-foreground" />
                <div className="min-w-0">
                  <bdi title={file.name} translate="no" className="block truncate text-sm font-medium text-foreground">{file.name}</bdi>
                  <p role={file.error ? "alert" : undefined}
                    className={cn("m-0 text-xs tabular-nums", file.error ? "text-error-text break-words" : "truncate text-muted-foreground")}>
                    {uploadState(file)}
                  </p>
                  {file.note ? <p className="m-0 text-xs text-warn break-words">{file.note}</p> : null}
                </div>
                <div className="flex items-center">
                  {file.error && !file.refused ? (
                    <button type="button" onClick={() => onRetry(file.localId)} aria-label={`Upload ${file.name} again`}
                      className="min-h-9 rounded-lg px-2 text-xs font-semibold text-accent-text hover:bg-hover pointer-coarse:min-h-11">
                      Try again
                    </button>
                  ) : null}
                  <button type="button" onClick={() => onRemove(file.localId)} aria-label={`${action} ${file.name}`} title={action}
                    className="inline-grid size-9 place-items-center rounded-lg text-muted-foreground hover:bg-hover hover:text-foreground pointer-coarse:size-11">
                    <X className="size-4" aria-hidden="true" />
                  </button>
                </div>
                {moves ? (
                  <span role="progressbar" aria-label={`Upload of ${file.name}`} aria-valuemin={0} aria-valuemax={100}
                    aria-valuenow={Math.floor(file.sent * 100)} className="usage-track upload-track col-span-full mt-1 w-auto me-2">
                    <span style={{ width: `${file.sent * 100}%` }} />
                  </span>
                ) : null}
              </li>
            );
          })}
        </ul>
      ) : null}
    </>
  );
}

/** The files that a sent message named, each opening in Files. */
export function SentFiles({ paths, onOpen, className }: {
  paths: string[];
  onOpen?: (path: string) => void;
  className?: string;
}) {
  if (!paths.length) return null;
  const look = "inline-flex min-h-9 max-w-full items-center gap-2 rounded-lg bg-black/20 px-2.5 text-sm font-medium text-white";
  return (
    <ul dir="ltr" aria-label="Attached files" className={cn("m-0 flex list-none flex-wrap gap-1.5 p-0", className)}>
      {paths.map((path) => {
        const name = fileName(path);
        const inside = <><FileIcon name={name} className="size-4 shrink-0" /><bdi translate="no" className="truncate">{name}</bdi></>;
        return (
          <li key={path} className="min-w-0 max-w-full">
            {onOpen ? (
              <button type="button" title={`Open ${name} in Files`} onClick={() => onOpen(path)}
                className={cn(look, "transition-colors hover:bg-black/30 pointer-coarse:min-h-11")}>{inside}</button>
            ) : <span className={look}>{inside}</span>}
          </li>
        );
      })}
    </ul>
  );
}
