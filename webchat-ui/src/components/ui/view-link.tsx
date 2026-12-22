import * as React from "react";
import { workspaceUrl } from "@/lib/workspaceState";
import type { ActiveView } from "@/types";

/** A page of the workspace as a real link: a plain click changes the view in place, and a new tab,
    a new window or a copied address work as they do for any link. */
export function ViewLink({ view, active, onOpen, children, ...props }: {
  view: ActiveView;
  active: boolean;
  onOpen: (view: ActiveView) => void;
} & Omit<React.AnchorHTMLAttributes<HTMLAnchorElement>, "href" | "onClick">) {
  return (
    <a {...props} href={workspaceUrl(view)} aria-current={active ? "page" : undefined}
      onClick={(event) => {
        if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        onOpen(view);
      }}>
      {children}
    </a>
  );
}
