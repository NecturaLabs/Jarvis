import { beforeEach, describe, expect, test } from "bun:test";
import { DEFAULT_PREFS } from "../src/lib/preferences";
import { accountPrefs, changedPrefs, stillUnsaved } from "../src/lib/preferenceSync";

const local = { ...DEFAULT_PREFS, theme: "dark" as const, textSize: "lg" as const, handsFree: true };

describe("settings follow the account", () => {
  beforeEach(() => { delete (globalThis as { matchMedia?: unknown }).matchMedia; });

  test("a new browser takes what the account chose, and defaults for the rest", () => {
    const { prefs, unsaved } = accountPrefs(DEFAULT_PREFS, { theme: "dark", timeFormat: "24h" }, "me", null);
    expect(prefs).toEqual({ ...DEFAULT_PREFS, theme: "dark", timeFormat: "24h" });
    expect(unsaved).toEqual({});
  });

  test("an account that never chose anything takes over this browser's settings", () => {
    const { prefs, unsaved } = accountPrefs(local, {}, "me", null);
    expect(prefs).toEqual(local);
    expect(unsaved).toEqual({ theme: "dark", textSize: "lg" });
  });

  test("someone else's settings in this browser are never taken over", () => {
    const { prefs, unsaved } = accountPrefs(local, {}, "me", { subject: "them", unsaved: { theme: "light" } });
    expect(prefs).toEqual(DEFAULT_PREFS);
    expect(unsaved).toEqual({});
  });

  test("a change the server has not taken yet wins over what it sent", () => {
    const { prefs, unsaved } = accountPrefs(local, { theme: "light" }, "me", { subject: "me", unsaved: { theme: "dark" } });
    expect(prefs.theme).toBe("dark");
    expect(unsaved).toEqual({ theme: "dark" });
  });

  test("hands-free listening stays with the browser", () => {
    expect(changedPrefs(DEFAULT_PREFS, { ...DEFAULT_PREFS, handsFree: true })).toEqual({});
    expect(accountPrefs(local, { theme: "light" }, "me", null).prefs.handsFree).toBe(true);
  });

  test("the system's own contrast is used but not saved as a choice", () => {
    (globalThis as { matchMedia?: unknown }).matchMedia = () => ({ matches: true });
    const { prefs, unsaved } = accountPrefs({ ...DEFAULT_PREFS, highContrast: true }, {}, "me", null);
    expect(prefs.highContrast).toBe(true);
    expect(unsaved).toEqual({});
    expect(accountPrefs(DEFAULT_PREFS, { highContrast: false }, "me", null).prefs.highContrast).toBe(false);
  });

  test("a setting changed again while it was being saved is still sent", () => {
    expect(stillUnsaved({ theme: "light", textSize: "lg" }, { theme: "dark", textSize: "lg" })).toEqual({ theme: "light" });
  });
});
