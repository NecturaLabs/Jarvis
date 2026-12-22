import { account } from "@contracts/limits.json";
import { discord_id, email } from "@contracts/patterns.json";
import type { AccessEntry, SignInProvider } from "@/types";

export type AccessApproval = { provider: SignInProvider; id: string };

/** Every approval behind one person's row; an older server sends only the row's own. */
export function approvalsOf(entry: AccessEntry): AccessApproval[] {
  return entry.approvals?.length ? entry.approvals : [{ provider: entry.provider, id: entry.id }];
}

export const PROVIDER_NAME = { google: "Google", discord: "Discord" } as const;

const whole = (pattern: string) => new RegExp(`^(?:${pattern})$`);

/** Whether the server takes this as a Google account's address. */
export const isEmail = (text: string) => text.length <= account.email_characters && whole(email).test(text.toLowerCase());

/** Whether the server takes this as a Discord user's ID. */
export const isDiscordId = (text: string) => whole(discord_id).test(text);
