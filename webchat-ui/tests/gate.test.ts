import { expect, test } from "bun:test";
import { gateScreen } from "../src/lib/gate";
import type { ServiceStatus } from "../src/types";

const open: ServiceStatus = { model: { reachable: true, state: "ready" }, line: { running: 0, waiting: 0, slots: 2 } };
const closed: ServiceStatus = { ...open, maintenance: true };
const MAINTENANCE = {
  mode: "maintenance", title: "Jarvis is under maintenance", copy: "We’ll be back soon.", tabTitle: "Under maintenance · Jarvis Chat",
} as const;

test("under maintenance everyone but the owner gets the same screen, and nothing more on it", () => {
  for (const gate of ["signin", "denied", "maintenance"] as const) {
    expect(gateScreen(gate, closed)).toEqual(MAINTENANCE);
  }
  expect(gateScreen("terms", closed)).toEqual(MAINTENANCE);
  expect(gateScreen("terms", closed, true).mode).toBe("terms");
});

test("a server that does not answer cannot sign anyone in", () => {
  expect(gateScreen("signin", null)).toEqual(MAINTENANCE);
  // A lost connection does not take the terms from under someone reading them.
  expect(gateScreen("terms", null).mode).toBe("terms");
});

test("while Jarvis is open the sign-in page says nothing more", () => {
  expect(gateScreen("signin", open)).toEqual({ mode: "signin", title: "Sign in to Jarvis", tabTitle: "Sign in · Jarvis Chat" });
  expect(gateScreen("signin", { ...open, model: { reachable: true, state: "loading" } }).mode).toBe("signin");
});

test("an account without access gets a page of its own", () => {
  expect(gateScreen("denied", open)).toEqual({ mode: "denied", title: "That account has no access", tabTitle: "No access · Jarvis Chat" });
});

test("a start that failed for another reason is not called maintenance", () => {
  expect(gateScreen("error", open)).toEqual({ mode: "error", title: "Jarvis Chat couldn’t load", tabTitle: "Jarvis Chat" });
});
