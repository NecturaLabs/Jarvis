import { reply_picture_type } from "@contracts/choices.json";
import { reply_picture } from "@contracts/limits.json";
import * as React from "react";
import { Maximize2 } from "lucide-react";
import { Skeleton } from "@/components/ui/skeleton";
import { call } from "@/lib/api";
import { cn } from "@/lib/utils";
import type { LightboxItem, LightboxState, ReplyImageRef } from "@/types";

const RASTER_TYPES = new Set(reply_picture_type);
const MAX_IMAGE_BYTES = reply_picture.bytes;

function ReplyImageCard({
  image,
  single,
  src,
  failed,
  onRetry,
  onOpen,
}: {
  image: ReplyImageRef;
  single: boolean;
  src: string | null;
  failed: boolean;
  onRetry: () => void;
  onOpen: () => void;
}) {
  return (
    <figure className="m-0 flex min-w-0 flex-col overflow-hidden rounded-xl fill border border-transparent bg-subtle">
      {src && !failed ? (
        <button
          type="button"
          onClick={onOpen}
          aria-label={`Enlarge image: ${image.caption}`}
          className="group relative block w-full overflow-hidden bg-code-bg focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring"
        >
          <img
            src={src}
            alt={image.caption}
            className={cn(
              "mx-auto block max-w-full object-contain transition-transform duration-200 motion-safe:group-hover:scale-[1.015]",
              single ? "max-h-80" : "h-48 w-full object-cover",
            )}
          />
          <span
            aria-hidden="true"
            className="pointer-events-none absolute right-2 top-2 inline-grid size-8 place-items-center rounded-lg border border-border bg-surface/85 text-foreground opacity-0 shadow-xs backdrop-blur-xs transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100 [@media(hover:none)]:opacity-90"
          >
            <Maximize2 className="size-3.5" />
          </span>
        </button>
      ) : !failed ? (
        <Skeleton className={cn("w-full rounded-none", single ? "h-56" : "h-48")} aria-label="Loading image" />
      ) : null}
      <figcaption
        dir="auto"
        className="flex flex-wrap items-center justify-between gap-2 border-t border-border px-3 py-2 text-start text-xs text-muted-foreground"
      >
        <span className="min-w-0 break-words">
          {failed ? `Image unavailable: ${image.caption}` : image.caption}
        </span>
        {failed ? (
          <button
            type="button"
            onClick={onRetry}
            className="hit-expand-sm min-h-7 shrink-0 rounded-md bg-hover px-2.5 py-0.5 text-xs font-medium text-foreground transition-colors hover:bg-active"
          >
            Try again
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
  onOpen: (state: LightboxState) => void;
}) {
  const clean = React.useMemo(() => {
    const unique = new Map<string, ReplyImageRef>();
    for (const image of images.slice(0, 4)) {
      if (image && typeof image.id === "string" && /^[0-9a-f]{32}$/.test(image.id)) {
        unique.set(image.id, {
          id: image.id,
          caption: (typeof image.caption === "string" && image.caption.slice(0, 300)) || "Image from the web",
        });
      }
    }
    return Array.from(unique.values());
  }, [images]);

  const [loaded, setLoaded] = React.useState<Record<string, string>>({});
  const [failed, setFailed] = React.useState<Record<string, boolean>>({});
  const [attempts, setAttempts] = React.useState<Record<string, number>>({});
  const urlsRef = React.useRef<Record<string, string>>({});

  const idsKey = clean.map((img) => `${img.id}:${attempts[img.id] ?? 0}`).join(",");

  React.useEffect(() => {
    const abort = new AbortController();
    const activeIds = new Set(clean.map((img) => img.id));

    // Revoke any URLs no longer present
    for (const [id, url] of Object.entries(urlsRef.current)) {
      if (!activeIds.has(id)) {
        URL.revokeObjectURL(url);
        delete urlsRef.current[id];
      }
    }

    for (const image of clean) {
      if (urlsRef.current[image.id] && !failed[image.id]) continue;
      setFailed((prev) => (prev[image.id] ? { ...prev, [image.id]: false } : prev));
      void (async () => {
        try {
          const response = await call(`/api/reply-image?id=${image.id}`, { signal: abort.signal });
          const mime = (response.headers.get("Content-Type") || "").split(";", 1)[0].trim().toLowerCase();
          if (!response.ok || !RASTER_TYPES.has(mime)) {
            throw new Error("Image unavailable");
          }
          const blob = await response.blob();
          if (abort.signal.aborted) return;
          if (blob.size === 0 || blob.size > MAX_IMAGE_BYTES) throw new Error("Image unavailable");
          const url = URL.createObjectURL(blob);
          const prevUrl = urlsRef.current[image.id];
          if (prevUrl) URL.revokeObjectURL(prevUrl);
          urlsRef.current[image.id] = url;
          setLoaded((prev) => ({ ...prev, [image.id]: url }));
        } catch {
          if (!abort.signal.aborted) {
            setFailed((prev) => ({ ...prev, [image.id]: true }));
          }
        }
      })();
    }

    return () => {
      abort.abort();
    };
  }, [idsKey]); // eslint-disable-line react-hooks/exhaustive-deps

  React.useEffect(() => {
    return () => {
      for (const url of Object.values(urlsRef.current)) {
        URL.revokeObjectURL(url);
      }
      urlsRef.current = {};
    };
  }, []);

  if (!clean.length) return null;

  const openAt = (clickedId: string) => {
    const items: LightboxItem[] = [];
    let targetIndex = 0;
    for (const img of clean) {
      const url = loaded[img.id];
      if (!url || failed[img.id]) continue;
      if (img.id === clickedId) targetIndex = items.length;
      items.push({
        src: url,
        caption: img.caption,
        alt: img.caption,
        filename: `${img.caption.slice(0, 40).replace(/[^a-zA-Z0-9_-]+/g, "-") || "image"}.png`,
      });
    }
    if (items.length > 0) {
      onOpen({ items, index: targetIndex });
    }
  };

  const single = clean.length === 1;

  return (
    <div
      aria-label="Images in this reply"
      className={cn(
        "mt-3 grid gap-3",
        single ? "max-w-[30rem] grid-cols-1" : "grid-cols-1 sm:grid-cols-2",
      )}
    >
      {clean.map((image) => (
        <ReplyImageCard
          key={image.id}
          image={image}
          single={single}
          src={loaded[image.id] ?? null}
          failed={Boolean(failed[image.id])}
          onRetry={() => setAttempts((prev) => ({ ...prev, [image.id]: (prev[image.id] ?? 0) + 1 }))}
          onOpen={() => openAt(image.id)}
        />
      ))}
    </div>
  );
}
