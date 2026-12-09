import { describe, expect, test } from "bun:test";
import { approvalsOf } from "../src/lib/access";
import type { AccessEntry } from "../src/types";

const entry: AccessEntry = {
  provider: "google",
  id: "a".repeat(64),
  label: "Tester",
  avatar: "",
  owner: false,
  active: true,
  invited_at: null,
  joined_at: null,
  last_seen_at: null,
  last_activity_at: null,
  last_activity: "",
};

describe("a person's approvals on the whitelist", () => {
  test("lists every approval the server merged into one person", () => {
    const both = { ...entry, approvals: [{ provider: "google", id: entry.id }, { provider: "discord", id: "1200" }] } as AccessEntry;
    expect(approvalsOf(both).map((a) => a.provider)).toEqual(["google", "discord"]);
  });

  test("falls back to the row's own approval from a server that sends none", () => {
    expect(approvalsOf(entry)).toEqual([{ provider: "google", id: entry.id }]);
  });
});
