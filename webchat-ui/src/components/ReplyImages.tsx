import * as React from "react";
import { Skeleton } from "@/components/ui/skeleton";
import { call } from "@/lib/api";
import type { ReplyImageRef } from "@/types";

const RASTER_TYPES = new Set(["image/png", "image/jpeg"]);
const MAX_IMAGE_BYTES = 512 * 1024;

function ReplyImage({
  image,
  onOpen,
}: {
  image: ReplyImageRef;
  onOpen: (url: string) => void;
}) {
  const [src, setSrc] = React.useState<string | null>(null);
  const [failed, setFailed] = React.useState(false);
  const [attempt, setAttempt] = React.useState(0);

  React.useEffect(() => {
    const abort = new AbortController();
    let url: string | undefined;
    setFailed(false);
    setSrc(null);
    async function load() {
      try {
        const response = await call(`/api/reply-image?id=${image.id}`, { signal: abort.signal });
        const mime = (response.headers.get("Content-Type") || "").split(";", 1)[0].trim().toLowerCase();
        if (!response.ok || !RASTER_TYPES.has(mime)) {
          throw new Error("Image unavailable");
        }
        const blob = await response.blob();
        if (abort.signal.aborted) return;
        if (blob.size === 0 || blob.size > MAX_IMAGE_BYTES) throw new Error("Image unavailable");
        url = URL.createObjectURL(blob);
        setSrc(url);
      } catch {
        if (!abort.signal.aborted) setFailed(true);
      }
    }
    void load();
    return () => {
      abort.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [image.id, attempt]);

  return (
    <figure className="m-0 max-w-full">
      {src && !failed ? (
        <button
          type="button"
          onClick={() => onOpen(src)}
          aria-label={`Enlarge image: ${image.caption}`}
          className="block max-w-full overflow-hidden rounded-xl border border-border bg-subtle hover:border-primary focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
        >
          <img
            src={src}
            alt={image.caption}
            onError={() => setFailed(true)}
            className="block max-h-48 max-w-full object-contain"
          />
        </button>
      ) : !failed ? (
        <Skeleton className="h-36 w-52 rounded-xl" aria-label="Loading image" />
      ) : null}
      <figcaption dir="auto" className="mt-1.5 flex flex-wrap items-center gap-2 break-words text-start text-xs text-muted-foreground">
        <span>{failed ? `Image unavailable: ${image.caption}` : image.caption}</span>
        {failed ? (
          <button
            type="button"
            onClick={() => setAttempt((n) => n + 1)}
            className="rounded-md border border-border bg-subtle px-2 py-0.5 text-xs font-medium text-foreground transition-colors hover:border-border-strong hover:bg-hover"
          >
            Retry
          </button>
        ) : null}
      </figcaption>
    </figure>
  );
}

export function ReplyImages({
  images,
  onOpen,
}: {
  images: ReplyImageRef[];
  onOpen: (url: string) => void;
}) {
  const unique = new Map<string, ReplyImageRef>();
  for (const image of images.slice(0, 4)) {
    if (image && typeof image.id === "string" && /^[0-9a-f]{32}$/.test(image.id)) {
      unique.set(image.id, {
        id: image.id,
        caption: (typeof image.caption === "string" && image.caption.slice(0, 300)) || "Image from the web",
      });
    }
  }
  if (!unique.size) return null;
  return (
    <div className="mt-3 flex flex-wrap gap-3" aria-label="Images in this reply">
      {[...unique.values()].map((image) => <ReplyImage key={image.id} image={image} onOpen={onOpen} />)}
    </div>
  );
}
