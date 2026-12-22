import * as React from "react";
import { cn } from "@/lib/utils";
import type { Profile } from "@/types";

export const roleOf = ({ owner, local }: Pick<Profile, "owner" | "local">) =>
  owner ? "Owner" : local ? "Local preview" : "Tester";

/** A person's picture, or their first letter when there is none or it does not load. */
export function PersonAvatar({ name, src, className }: { name: string | null; src?: string; className?: string }) {
  const [failed, setFailed] = React.useState("");
  return (
    <span aria-hidden="true"
      className={cn("grid shrink-0 place-items-center overflow-hidden bg-active text-xs font-semibold text-foreground", className)}>
      {src && src !== failed
        ? <img src={src} alt="" onError={() => setFailed(src)} className="size-full object-cover" />
        : (Array.from(name || "J")[0] ?? "J").toUpperCase()}
    </span>
  );
}
