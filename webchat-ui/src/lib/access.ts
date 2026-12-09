import type { AccessEntry } from "@/types";

export type AccessApproval = { provider: "google" | "discord"; id: string };

/** Every approval behind one person's row; an older server sends only the row's own. */
export function approvalsOf(entry: AccessEntry): AccessApproval[] {
  return entry.approvals?.length ? entry.approvals : [{ provider: entry.provider, id: entry.id }];
}

export const PROVIDER_NAME = { google: "Google", discord: "Discord" } as const;
