import { document as shown } from "@contracts/pages.json";
import * as React from "react";
import { DocumentTextSkeleton } from "@/components/ui/skeleton";
import { API } from "@/lib/api";
import { cn } from "@/lib/utils";

/**
 * An HTML artifact, loaded from an address of its own: its header lets only the script of Jarvis's
 * reports run. With the `revision` it is what the view around it holds, or a line that says it changed.
 */
export function ArtifactFrame({ path, revision, title }: { path: string; revision?: string; title: string }) {
  const [loaded, setLoaded] = React.useState(false);
  const query = new URLSearchParams(revision ? { path, revision } : { path });
  return (
    <div className="grid grow">
      {!loaded && (
        <div className="col-start-1 row-start-1 overflow-hidden px-1 py-2 md:px-4">
          <DocumentTextSkeleton label="Opening preview" />
        </div>
      )}
      <iframe
        title={title}
        sandbox={shown.rights.join(" ")}
        src={`${API}/api/artifact/preview?${query}`}
        onLoad={() => setLoaded(true)}
        className={cn("artifact-frame col-start-1 row-start-1", !loaded && "invisible")}
      />
    </div>
  );
}
