import React, { useState } from "react";
import { createRoot } from "react-dom/client";
import { GateView } from "../src/components/GateView";
import { SettingsDialog, type SettingsTab } from "../src/components/SettingsDialog";
import { DEFAULT_PREFS } from "../src/lib/preferences";
import { DeviceApprovalDialog, DevicesSection } from "../src/components/DevicesView";
import { UsageView } from "../src/components/UsageView";
import { installTooltips } from "../src/lib/tooltips";


const node = document.getElementById("root")!;
const root = createRoot(node);

const noop = () => {};
const sample = { name: "Jarvis", personality: "", voice: "av", voices: [] };
const requests: Array<{ url: string; method?: string }> = [];
const device = { id: "d1", name: "Fixture long computer", system: "Linux", version: "1", seen: 1700000000 };
const windowData = { used: 3, limit: 100, resets: null };
const usage = { five_hours: windowData, week: windowData, tier: "T1", paused: false };
const accounts = { accounts: [{ profile: "p1", label: "Fixture account", owner: false, usage, computers: [device] }], changes: [] };
let accountsFail = false;
globalThis.fetch = async (input, init) => {
  const url = String(input);
  requests.push({ url, method: init?.method });
  if (url === "/api/devices/code") return new Promise<Response>(() => {});
  if (url === "/api/devices") return Response.json({ devices: [device] });
  if (url === "/api/accounts") {
    return accountsFail ? Response.json({ error: "Fixture 503" }, { status: 503 }) : Response.json(accounts);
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
  const [tab, setTab] = useState<SettingsTab | null>("personality");
  const [data, setData] = useState(sample);
  return <>
    <button onClick={() => setTab("personality")}>Reopen settings</button>
    <SettingsDialog tab={tab} tabs={["personality", "appearance"]} onTab={setTab} onClose={() => setTab(null)} onDirtyChange={noop}
      prefs={DEFAULT_PREFS} onPrefs={noop}
      personality={{ data, error: "", onRetry: noop, onSave: async (payload) => setData((prev) => ({ ...prev, ...payload })) }}
      account={{ profile: { name: "Fixture", avatar: "", owner: false, local: false, sandbox: false }, loading: false, linkingProvider: null, spotifyEnabled: false, spotifyLinked: false, statusText: "",
        statusTone: "", disconnecting: false, onLinkProvider: noop, onDisconnectSpotify: noop }}
      diagnostics={{ data: null, errorText: "" }} />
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
    root.render(<GateView mode="terms" title="Consent" copy="" isLocal={false}
      onOpenAppearance={noop} onOtherAccount={noop} onFocusHeld={noop}
      onAcceptTerms={async () => {
        await new Promise((resolve) => setTimeout(resolve, 60)); // long enough to be drawn as sending
        if (++submits === 1) throw Error("Fixture rejection");
      }} />);
    await wait(() => document.querySelector('[role="checkbox"]'), "no consent checkbox");
    document.querySelector<HTMLButtonElement>('[role="checkbox"]')!.click();
    await wait(() => !button(/agree and continue/i)?.disabled, "not ready to accept");
    button(/agree and continue/i)!.focus();
    button(/agree and continue/i)!.click();
    await wait(alert, "rejected consent produced no inline alert");
    assert(document.activeElement === button(/try again/i), "the button lost the focus while it was sending");
    assert(document.querySelector('[role="checkbox"]')?.getAttribute("aria-checked") === "true", "lost consent choice");
    button(/try again|agree and continue/i)!.click();
    await wait(() => submits === 2 && !alert(), "could not retry consent");
  },
  async profile() {
    root.render(<ProfileFixture />);
    const field = () => document.querySelector("textarea");
    const section = (name: string) => Array.from(document.querySelectorAll<HTMLElement>('[role="tab"]')).find((el) => el.textContent === name)!;
    await wait(field, "no personality field");
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(field()!, "Fixture draft");
    field()!.dispatchEvent(new Event("input", { bubbles: true }));
    await wait(() => !button(/^Save$/)?.disabled, "the edit did not set a draft");
    section("Appearance").dispatchEvent(new MouseEvent("mousedown", { bubbles: true, button: 0 }));
    await wait(() => !field(), "the section did not change");
    section("Personality").dispatchEvent(new MouseEvent("mousedown", { bubbles: true, button: 0 }));
    await wait(field, "the personality section did not come back");
    assert(field()!.value === "Fixture draft", "another section erased the personality draft");
    button(/close settings/i)!.click();
    await wait(() => button(/keep editing/i), "no guard for deliberate close");
    button(/keep editing/i)!.click();
    await wait(field, "keep editing did not return to the draft");
    assert(field()!.value === "Fixture draft", "keep editing erased the personality draft");
    button(/close settings/i)!.click();
    await wait(() => button(/^Save$/), "no way to save on close");
    button(/^Save$/)!.click();
    await wait(() => !dialog(), "saving did not close the settings");
    button(/reopen settings/i)!.click();
    await wait(field, "settings did not reopen");
    assert(field()!.value === "Fixture draft", "the saved personality was not shown");
  },
  async pause() {
    root.render(<UsageView />);
    const menu = () => button(/^Actions for Fixture account|Fixture account/)!;
    await wait(menu, "no account menu");
    menu().click();
    await wait(() => button(/^Pause( access)?( for.*)?$/), "no account pause button");
    button(/^Pause( access)?( for.*)?$/)!.click();
    await wait(() => dialog() || requests.some((request) => request.method === "POST"), "no pause response");
    assert(!requests.some((request) => request.method === "POST"), "pause sent a request before confirmation");
    assert(dialog().textContent?.includes("Fixture account"), "confirmation omitted account");
    button(/cancel/i, dialog())!.click();
    await wait(() => !dialog(), "confirmation did not close");
    assert(!requests.some((request) => request.method === "POST"), "cancelling pause sent a request");
    menu().click();
    await wait(() => button(/^Pause( access)?( for.*)?$/), "the account menu did not open again");
    button(/^Pause( access)?( for.*)?$/)!.click();
    await wait(dialog, "could not reopen pause confirmation");
    button(/^Pause access$/, dialog())!.click();
    await wait(alert, "failed action did not announce an error");
    assert(alert()!.closest("li")?.textContent?.includes("Fixture account"), "error was not beside affected row");
  },
  async phoneSettings() {
    function Fixture() {
      const [tab, setTab] = useState<SettingsTab | null>("account");
      return <SettingsDialog tab={tab} tabs={["account", "appearance"]} onTab={setTab} onClose={() => setTab(null)} onDirtyChange={noop} fromMenu
        prefs={DEFAULT_PREFS} onPrefs={noop} personality={{ data: sample, error: "", onRetry: noop, onSave: async () => {} }}
        account={{ profile: { name: "Fixture", avatar: "", owner: false, local: false, sandbox: false }, loading: false, linkingProvider: null, spotifyEnabled: false,
          spotifyLinked: false, statusText: "", statusTone: "", disconnecting: false, onLinkProvider: noop, onDisconnectSpotify: noop }}
        diagnostics={{ data: null, errorText: "" }} />;
    }
    root.render(<Fixture />);
    const seen = (selector: string) => Boolean(document.querySelector<HTMLElement>(selector)?.offsetParent);
    await wait(() => seen(".settings-tabs"), "the list of sections did not open first");
    assert(!seen(".settings-panel"), "a section shows under the list");
    Array.from(document.querySelectorAll<HTMLElement>('[role="tab"]')).find((el) => el.textContent === "Appearance")!.click();
    await wait(() => seen(".settings-panel") && !seen(".settings-tabs"), "the section did not take the list's place");
    assert(document.querySelector(".settings-panel")!.contains(document.activeElement), "the focus stayed behind");
    button(/^Settings$/)!.click();
    await wait(() => seen(".settings-tabs"), "there is no way back to the list");
  },
  async tooltip() {
    installTooltips();
    root.render(<><button title="Attach image (Ctrl+U)">+</button><button id="mute" title="Mute"><svg /></button></>);
    await wait(() => document.querySelector("#mute"), "no buttons");
    const [attach, mute] = Array.from(document.querySelectorAll<HTMLElement>("button"));
    const point = (el: Element) => el.dispatchEvent(new PointerEvent("pointerover", { bubbles: true, pointerType: "mouse" }));
    const tip = () => document.querySelector<HTMLElement>(".tooltip:popover-open");
    point(attach);
    await wait(tip, "no tooltip");
    assert(tip()!.textContent === "Attach imageCtrl+U" && attach.title === "", "the browser's own tooltip shows too");
    point(mute);
    assert(attach.title === "Attach image (Ctrl+U)", "the title did not come back");
    assert(mute.getAttribute("aria-label") === "Mute", "the button lost its name");
    mute.removeAttribute("title"); // as React does when there is nothing to say any more
    point(document.body);
    assert(!mute.hasAttribute("title") && !mute.hasAttribute("aria-label"), "an old title came back");
    assert(!tip(), "the tooltip stayed");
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
    accountsFail = true;
    root.render(<UsageView />);
    await wait(alert, "a failed first read was not announced");
    accountsFail = false;
    button(/try again/i)!.click();
    await wait(() => document.querySelector('[role="meter"]'), "retry did not load usage");
    assert(!alert(), "the error stayed after a good read");
    assert(document.documentElement.scrollWidth <= innerWidth, "the page scrolls sideways");
  },
};

Object.assign(window, {
  exercise: async () => {
    const key = new URLSearchParams(location.search).get("case") as keyof typeof tests;
    await tests[key]();
    return key + " passed";
  },
});
