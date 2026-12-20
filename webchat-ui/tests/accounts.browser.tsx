import React, { useState } from "react";
import { createRoot } from "react-dom/client";
import { GateView } from "../src/components/GateView";
import { ProfileSettingsDialog } from "../src/components/Dialogs";
import { DeviceApprovalDialog, DevicesSection } from "../src/components/DevicesView";
import { UsageView } from "../src/components/UsageView";


const node = document.getElementById("root")!;
const root = createRoot(node);

const noop = () => {};
const sample = { name: "Jarvis", personality: "", voice: "av", voices: [] };
const requests: Array<{ url: string; method?: string }> = [];
const device = { id: "d1", name: "Fixture long computer", system: "Linux", version: "1", seen: 1700000000 };
const windowData = { used: 3, limit: 100, resets: null };
const usage = { five_hours: windowData, week: windowData, tier: "T1", paused: false };
const accounts = { accounts: [{ profile: "p1", label: "Fixture account", owner: false, usage, computers: [device] }], changes: [] };
let usageReads = 0;
globalThis.fetch = async (input, init) => {
  const url = String(input);
  requests.push({ url, method: init?.method });
  if (url === "/api/devices/code") return new Promise<Response>(() => {});
  if (url === "/api/devices") return Response.json({ devices: [device] });
  if (url === "/api/accounts") return Response.json(accounts);
  if (url === "/api/usage") {
    if (++usageReads === 1) return Response.json({ error: "Fixture 503" }, { status: 503 });
    return Response.json({ usage });
  }
  return Response.json({ error: "Fixture conflict" }, { status: 409 });
};

const wait = (predicate: () => unknown, message: string) => new Promise<void>((resolve, reject) => {
  const start = performance.now();
  const run = () => {
    if (predicate()) return resolve();
    if (performance.now() - start > 1700) return reject(Error(message));
    requestAnimationFrame(run);
  };
  run();
});
const button = (name: RegExp, inside: ParentNode = document) =>
  Array.from(inside.querySelectorAll("button")).find((el) => name.test(el.getAttribute("aria-label") || el.textContent || ""));
const dialog = () => document.querySelector('dialog[open], [role="dialog"]')!;
const alert = () => document.querySelector('[role="alert"]');
const assert = (value: unknown, message: string) => { if (!value) throw Error(message); };

function ProfileFixture() {
  const [open, setOpen] = useState(true);
  const [data, setData] = useState(sample);
  return <>
    <button onClick={() => setOpen(true)}>Reopen profile</button>
    <ProfileSettingsDialog open={open} data={data} profileError="" onRetry={noop} onOpenChange={setOpen}
      onSave={async (payload) => setData((prev) => ({ ...prev, ...payload }))}
      onOpenVoices={() => { setData({ ...sample, voice: "another" }); setOpen(false); }} />
  </>;
}

let submits = 0;
const tests = {
  async reviewPending() {
    root.render(<DeviceApprovalDialog open initialCode="KXRT-BPQM" onClose={noop} />);
    await wait(() => requests.some((request) => request.url === "/api/devices/code"), "fixture never began code check");
    const field = document.querySelector<HTMLInputElement>("input")!;
    await wait(() => field.disabled || field.readOnly, "the code remains editable during its active check");
    assert(!button(/^Allow$/), "approval is available before the computer identity returns");
  },
  async consent() {
    root.render(<GateView mode="terms" title="Consent" copy="" isLocal={false} statusState="up" statusDetail=""
      theme="system" onCycleTheme={noop} onOpenAccessibility={noop} onRetry={noop}
      onAcceptTerms={async () => { if (++submits === 1) throw Error("Fixture rejection"); }} />);
    await wait(() => document.querySelector('[role="checkbox"]'), "no consent checkbox");
    document.querySelector<HTMLButtonElement>('[role="checkbox"]')!.click();
    await wait(() => !button(/agree and continue/i)?.disabled, "not ready to accept");
    button(/agree and continue/i)!.click();
    await wait(alert, "rejected consent produced no inline alert");
    assert(document.querySelector('[role="checkbox"]')?.getAttribute("aria-checked") === "true", "lost consent choice");
    button(/try again|agree and continue/i)!.click();
    await wait(() => submits === 2 && !alert(), "could not retry consent");
  },
  async profile() {
    root.render(<ProfileFixture />);
    await wait(() => document.querySelector("textarea"), "no profile draft field");
    const field = document.querySelector("textarea")!;
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(field, "Fixture draft");
    field.dispatchEvent(new Event("input", { bubbles: true }));
    await wait(() => document.body.textContent?.includes("Unsaved changes"), "edit setup did not set draft");
    button(/^open speech$/i)!.click();
    await wait(() => !dialog(), "profile did not leave for Speech");
    button(/reopen profile/i)!.click();
    await wait(() => document.querySelector("textarea"), "profile did not reopen");
    assert(document.querySelector("textarea")!.value === "Fixture draft", "voice update erased personality draft");
    button(/close profile/i)!.click();
    await wait(() => button(/keep editing/i), "no guard for deliberate close");
    button(/keep editing/i)!.click();
    await wait(() => !button(/keep editing/i), "keep editing did not reopen profile");
    assert(document.querySelector("textarea")!.value === "Fixture draft", "keep editing erased personality draft");
  },
  async pause() {
    root.render(<UsageView owner />);
    await wait(() => button(/^Pause( access)?( for.*)?$/), "no account pause button");
    button(/^Pause( access)?( for.*)?$/)!.click();
    await wait(() => dialog() || requests.some((request) => request.method === "POST"), "no pause response");
    assert(!requests.some((request) => request.method === "POST"), "pause sent a request before confirmation");
    assert(dialog().textContent?.includes("Fixture account"), "confirmation omitted account");
    button(/cancel/i, dialog())!.click();
    await wait(() => !dialog(), "confirmation did not close");
    assert(!requests.some((request) => request.method === "POST"), "cancelling pause sent a request");
    button(/^Pause( access)?( for.*)?$/)!.click();
    await wait(dialog, "could not reopen pause confirmation");
    button(/^Pause access$/, dialog())!.click();
    await wait(alert, "failed action did not announce an error");
    assert(alert()!.closest("li")?.textContent?.includes("Fixture account"), "error was not beside affected row");
  },
  async device() {
    root.render(<DevicesSection />);
    await wait(() => button(/^Sign out/), "no device sign-out button");
    button(/^Sign out/)!.click();
    await wait(() => dialog() || requests.some((request) => request.method === "POST"), "no sign-out response");
    assert(!requests.some((request) => request.method === "POST"), "sign-out sent a request before confirmation");
    assert(dialog().textContent?.includes("Fixture long computer"), "confirmation omitted computer");
    button(/cancel/i, dialog())!.click();
    await wait(() => !dialog(), "confirmation did not close");
    assert(!requests.some((request) => request.method === "POST"), "cancelling sign-out sent a request");
  },
  async usage() {
    root.render(<UsageView owner={false} />);
    await wait(alert, "initial Usage failure was not announced");
    const retry = button(/refresh|retry|try again/i);
    assert(retry, "Usage had no in-place retry");
    retry!.click();
    await wait(() => document.querySelector('[role="meter"]'), "retry did not load usage");
    assert(document.querySelector("time"), "successful refresh had no last-updated time");
  },
};

Object.assign(window, {
  exercise: async () => {
    const key = new URLSearchParams(location.search).get("case") as keyof typeof tests;
    await tests[key]();
    return key + " passed";
  },
});
