import * as React from "react";
import { createPortal } from "react-dom";

/**
 * The slot beside the page's name, where a page puts its actions. A page kept in the background
 * passes `null` and shows none; without a header (a test) they stay where the page puts them.
 */
export function PageActions({ host, children }: { host?: HTMLElement | null; children: React.ReactNode }) {
  if (host === null) return null;
  return host ? createPortal(children, host) : <div className="flex items-center gap-1">{children}</div>;
}
