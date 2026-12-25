/** Disposable browser fixture for what needs a real page: focus, Escape, folding and scrolling. */
import React, { useState } from "react";
import { createRoot } from "react-dom/client";
import { App } from "../src/App";
import { ChatView } from "../src/components/ChatView";
import { TodoList } from "../src/components/TodoList";
import { WorkspaceActionDialog } from "../src/components/WorkspaceActionDialog";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "../src/components/ui/dialog";
import type { TodoItem } from "../src/types";

const root = createRoot(document.getElementById("root")!);
const noop = () => {};
const wait = (predicate: () => unknown, message: string) => new Promise<void>((resolve, reject) => {
  const start = performance.now();
  const run = () => {
    if (predicate()) return resolve();
    if (performance.now() - start > 1700) return reject(Error(message));
    requestAnimationFrame(run);
  };
  run();
});
const settle = () => new Promise((resolve) => setTimeout(resolve, 80));
const button = (name: string) => [...document.querySelectorAll<HTMLButtonElement>("button")].find((el) => el.textContent === name)!;
const assert = (value: unknown, message: string) => { if (!value) throw Error(message); };
const press = (el: HTMLElement) => { el.focus(); el.click(); };
const escape = () => document.activeElement!.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
const dialogs = () => document.querySelectorAll('[role="dialog"][aria-modal="true"]').length;

function Windows() {
  const [first, setFirst] = useState(false);
  const [second, setSecond] = useState(false);
  const [row, setRow] = useState(true);
  return <main id="main" tabIndex={-1}>
    {row ? <button onClick={() => setFirst(true)}>Open</button> : null}
    <Dialog open={first} onOpenChange={setFirst}>
      <DialogContent><DialogHeader><DialogTitle>Settings</DialogTitle></DialogHeader><button onClick={() => setSecond(true)}>Ask</button></DialogContent>
    </Dialog>
    {second ? <WorkspaceActionDialog title="Remove the row?" description="It goes." confirmLabel="Remove"
      onCancel={() => setSecond(false)} onConfirm={() => { setSecond(false); setFirst(false); setRow(false); }} /> : null}
  </main>;
}

const list = (last: TodoItem["status"]): TodoItem[] => [
  { content: "Collect data", status: "completed" }, { content: "Write it up", status: last },
];

const messages = Array.from({ length: 40 }, (_, i) => ({
  id: `m${i}`, role: i % 2 ? "assistant" : "user", content: `Message ${i}. ${"Some words to fill a few lines. ".repeat(8)}`, turn: i, sent: 1700000000000,
}));
function chat(props: Record<string, unknown>) {
  const all = {
    home: { recent: [], onChat: noop }, profile: { name: "Example", speech: false }, assistantName: "Jarvis", messages,
    chatLoading: false, refreshingChat: false, onRetryLoad: noop, chatViewKey: 1, chatId: "a", busy: false, inputValue: "", errorText: "",
    notice: null, onNoticeHold: noop, statusText: "", contextState: null, liveRun: null, otherRun: null, pendingImages: [], pendingFiles: [], onRemoveFile: noop, onRetryFile: noop, recording: false,
    slashCommands: [], responseMode: "stream", queue: { held: false, items: [] }, effort: "low", reduceMotion: true, voice: { kind: "off" }, wakePhrases: [],
    inputRef: { current: null }, onInputChange: noop, onSubmit: noop, ...props,
  } as unknown as React.ComponentProps<typeof ChatView>;
  root.render(<ChatView {...all} />);
}
const conversation = () => document.querySelector<HTMLElement>('[aria-label="Conversation"]')!;

const member = {
  subject: "u1", name: "Example", owner: false, sandbox: true, consented: true, login: { discord: true, google: true },
  context_window: 1000, chats: [], run: null,
};
/** A server for the whole page, whose state a test changes, and the page's 15-second check, run by hand. */
function standIn() {
  const site = {
    closed: false, reachable: true, failing: false, person: null as typeof member | null, visited: [] as string[],
    async check() {
      await settle(); // the check that belongs to the screen now shown
      checks.forEach((run) => run());
    },
    held: false,
    /** Leave the next question of who is here without an answer, until the returned function is called. */
    holdNext: () => {
      site.held = false;
      hold = new Promise<void>((resolve) => { release = resolve; });
      return () => release();
    },
  };
  let hold: Promise<void> | null = null;
  let release = noop;
  const checks = new Map<number, () => void>();
  const { setInterval, clearInterval } = window;
  window.setInterval = ((run: () => void, ms?: number) => {
    const id = setInterval(run, ms);
    if (ms === 15000) checks.set(id, run);
    return id;
  }) as typeof window.setInterval;
  window.clearInterval = (id) => { checks.delete(id as number); clearInterval(id); };
  history.pushState = history.replaceState = (_state, _title, url) => { site.visited.push(String(url)); };
  globalThis.fetch = (async (input: RequestInfo | URL) => {
    const url = String(input);
    if (!site.reachable) throw new TypeError("Failed to fetch");
    const status = {
      model: { reachable: true, state: "ready" }, line: { running: 0, waiting: 0, slots: 2 }, ui_build: "", maintenance: site.closed,
    };
    if (url.includes("/api/me")) {
      const { closed, person } = site;
      if (hold) { const answer = hold; hold = null; site.held = true; await answer; }
      if (site.failing) return Response.json({ error: "Fixture failure" }, { status: 500 });
      if (person && closed && !person.owner) return Response.json({ error: "Fixture maintenance" }, { status: 503 });
      return Response.json({ ...(person ?? { ...member, subject: null, name: null, consented: false }), status });
    }
    if (url.includes("/api/consent")) { site.person = member; return Response.json({}); }
    if (url.includes("/api/status")) return Response.json(status);
    return Response.json({ status, usage: null, subject: "u1" });
  }) as typeof fetch;
  return site;
}

const tests = {
  async windows() {
    root.render(<Windows />);
    await wait(() => button("Open"), "nothing drawn");
    press(button("Open"));
    await wait(() => button("Ask"), "the window did not open");
    press(button("Ask"));
    await wait(() => dialogs() === 2, "the question did not open");
    escape();
    await settle();
    assert(dialogs() === 1 && button("Ask"), "Escape closed more than the front window");
    assert(document.activeElement === button("Ask"), "the focus did not go back to what asked");
    escape();
    await wait(() => dialogs() === 0, "Escape did not close the window");
    press(button("Open"));
    await wait(() => button("Ask"), "the window did not open again");
    press(button("Ask"));
    await wait(() => button("Remove"), "no way to confirm");
    press(button("Remove"));
    await wait(() => !button("Open") && dialogs() === 0, "the row stayed");
    await wait(() => document.activeElement?.id === "main", "the focus was lost with the removed row");
  },
  async todos() {
    const details = () => document.querySelector("details")!;
    root.render(<TodoList id="t1" todos={list("in_progress")} live />);
    await wait(details, "no list");
    await settle();
    assert(details().open, "a list in progress starts folded");
    root.render(<TodoList id="t1" todos={list("completed")} />);
    await settle();
    assert(!details().open, "a list nobody touched stayed open after its run");
    details().querySelector("summary")!.click();
    await settle();
    root.render(<TodoList id="t1" todos={[...list("completed")]} live />);
    await settle();
    assert(details().open, "a list opened by hand folded itself");
    root.render(null);
    await settle();
    root.render(<TodoList id="t1" todos={list("completed")} />);
    await settle();
    assert(details().open, "the reader's choice was forgotten");
  },
  async chatFailure() {
    let asked = 0;
    const question = { ...messages[1], id: "q", content: "Which one?\n1. A house (Recommended)\n2. A flat\n3. An office" };
    chat({ messages: [], loadError: "You’re offline.", onRetryLoad: () => { asked += 1; } });
    await wait(() => document.querySelector('[role="alert"]'), "the failure was not said");
    assert(document.querySelector("form")!.inert, "a chat that did not load takes a message");
    assert(conversation(), "the home page took the chat's place");
    press(button("Try again"));
    assert(asked === 1, "Try again did nothing");
    chat({ loadError: "You’re offline." });
    await wait(() => document.querySelectorAll('[aria-label="Messages"] > li').length, "the messages already shown went away");
    assert(document.querySelectorAll('[role="alert"]').length === 1, "the failure is not said once");
    chat({ messages: [messages[0], question], onAnswer: noop, loadError: "You’re offline.",
      queue: { held: false, items: [{ id: "q1", text: "Then the next thing" }] } });
    await wait(() => button("Send answer"), "the question went away");
    const closedQuestion = () => button("Send answer").disabled && button("Send answer").form!.querySelector("fieldset")!.disabled;
    assert(closedQuestion(), "a question can be answered in a chat that did not load");
    assert([...document.querySelectorAll("*")].some((el) => el.textContent?.includes("Then the next thing") && el.closest("[inert]")),
      "a waiting message can be sent from a chat that did not load");
    chat({ messages: [messages[0], question], onAnswer: noop, inputValue: "My own words" });
    await wait(() => button("Send answer") && !button("Send answer").disabled, "typing took the question away");
    chat({});
    await wait(() => !document.querySelector('[role="alert"]') && !document.querySelector("form")!.inert, "the chat stayed closed");
  },
  async readingPlace() {
    const end = () => conversation().scrollHeight - conversation().scrollTop - conversation().clientHeight;
    chat({});
    await wait(() => conversation()?.scrollHeight > 2000 && document.querySelectorAll('[aria-label="Messages"] > li').length === 40, "the chat was not drawn");
    await settle();
    assert(end() < 2, "a chat does not open at its end");
    conversation().scrollTop = 300;
    await settle();
    chat({ chatId: "b", chatViewKey: 2, messages: messages.slice(0, 30) });
    await settle();
    assert(end() < 2, "another chat opened at the first one's place");
    chat({ chatViewKey: 3 });
    await wait(() => Math.abs(conversation().scrollTop - 300) < 60, `the place was lost: ${conversation().scrollTop}`);
    chat({ chatId: "b", chatViewKey: 4, messages: messages.slice(0, 30) });
    await settle();
    chat({ chatViewKey: 5, messages: [...messages, { ...messages[1], id: "new", turn: 41 }] });
    await settle();
    assert(end() < 2, "a chat with a new reply does not open at its end");
    conversation().scrollTop = 300;
    await settle();
    chat({ chatId: "b", chatViewKey: 6, messages: messages.slice(0, 30) });
    await settle();
    // The copy kept in the page comes first, then the server's, with one more message.
    const kept = [...messages, { ...messages[1], id: "new", turn: 41 }];
    chat({ chatViewKey: 7, messages: kept, refreshingChat: true });
    await wait(() => Math.abs(conversation().scrollTop - 300) < 60, "the kept copy did not open at the place");
    chat({ chatViewKey: 7, messages: [...kept, { ...messages[0], id: "newer" }] });
    await wait(() => end() < 2, "a newer copy with more messages did not open at its end");
    // Leaving while the server's copy is awaited: the next chat is read from its own place.
    conversation().scrollTop = 300;
    await settle();
    const more = [...kept, { ...messages[0], id: "newer" }];
    chat({ chatViewKey: 8, messages: more, refreshingChat: true });
    await settle();
    const longer = [...more, { ...messages[1], id: "c1" }, { ...messages[0], id: "c2" }];
    chat({ chatId: "c", chatViewKey: 9, messages: longer, refreshingChat: true });
    await settle();
    conversation().scrollTop = 500;
    await settle();
    chat({ chatId: "c", chatViewKey: 9, messages: [...longer] });
    await settle();
    assert(Math.abs(conversation().scrollTop - 500) < 60, "one chat's place moved the reader in the next chat");
  },
  async scrollUp() {
    // The last reply is a little taller than the conversation, as in a window of middling height.
    const reply = { ...messages[1], id: "last", turn: 41, content: "A paragraph of the last reply.\n\n".repeat(Math.ceil(innerHeight / 36)) };
    chat({ messages: [...messages, reply] });
    await wait(() => conversation()?.scrollHeight > 2000, "the chat was not drawn");
    await settle();
    const height = conversation().clientHeight;
    const last = document.querySelector('[aria-label="Messages"]')!.lastElementChild!;
    assert(last.clientHeight > height, `the reply is too short for this test: ${last.clientHeight} in ${height}`);
    for (let step = 0; step < 24; step++) {
      const before = conversation().scrollTop;
      conversation().scrollTop = before - 12;
      await settle();
      assert(Math.abs(conversation().scrollTop - (before - 12)) < 2, `step ${step} up went from ${before} to ${conversation().scrollTop}`);
      assert(conversation().clientHeight === height, `step ${step} up changed the height from ${height} to ${conversation().clientHeight}`);
    }
    // A reply that is still written does not pull a reader back who went up by one small step.
    const growing = (parts: number) => ({ ...reply, id: "live", turn: 42, streaming: true, content: "Another paragraph of it.\n\n".repeat(parts) });
    chat({ messages: [...messages, reply, growing(12)], busy: true });
    await settle();
    const away = () => conversation().scrollHeight - conversation().scrollTop - conversation().clientHeight;
    assert(away() < 2, "a new reply is not followed");
    conversation().scrollTop -= 30;
    await settle();
    const place = conversation().scrollTop;
    chat({ messages: [...messages, reply, growing(20)], busy: true });
    await settle();
    assert(Math.abs(conversation().scrollTop - place) < 2, `the reply pulled the reader from ${place} to ${conversation().scrollTop}`);
    await wait(() => button("Resume scrolling"), "no way back to the end");
    press(button("Resume scrolling"));
    await settle();
    chat({ messages: [...messages, reply, growing(30)], busy: true });
    await settle();
    assert(away() < 2, "the reply is not followed again");
    // So does going back down to the end by hand.
    conversation().scrollTop -= 30;
    await settle();
    conversation().scrollTop += 30;
    await settle();
    chat({ messages: [...messages, reply, growing(40)], busy: true });
    await settle();
    assert(away() < 2, "the reply is not followed after a scroll back to the end");
  },
  async openChat() {
    let down = false;
    const visited: string[] = [];
    // A file has no address to change.
    history.pushState = history.replaceState = (_state, _title, url) => { visited.push(String(url)); };
    const status = { state: "up", busy: 0, slots: 1, queue: 0, ui_build: "" };
    const chats = [{ id: "a", title: "First chat", updated: 3 }, { id: "b", title: "Second chat", updated: 2 }, { id: "gone", title: "Removed chat", updated: 1 }];
    globalThis.fetch = (async (input: RequestInfo | URL) => {
      const url = String(input);
      if (down && !url.includes("/api/me") && !url.includes("version")) throw new TypeError("Failed to fetch");
      if (url.includes("/api/me")) return Response.json({ subject: "u1", name: "Example", owner: false, sandbox: true, consented: true, login: {}, context_window: 1000, status, chats, run: null });
      if (url.includes("chat=gone")) return Response.json({ error: "This chat could not be found." }, { status: 404 });
      const id = /chat=(\w+)/.exec(url)?.[1];
      if (id) return Response.json({ id, title: id === "a" ? "First chat" : "Second chat", messages: [{ role: "user", content: `Words in ${id}` }, { role: "assistant", content: `Reply in ${id}` }] });
      return Response.json({ status, usage: null, subject: "u1" });
    }) as typeof fetch;
    root.render(<App />);
    const row = (title: string) => [...document.querySelectorAll<HTMLElement>("aside a")].find((el) => el.textContent === title);
    const shows = (words: string) => document.querySelector("#main")?.textContent?.includes(words);
    await wait(() => row("Second chat"), "the page did not load");
    down = true;
    row("Second chat")!.click();
    await wait(() => document.querySelector('#main [role="alert"]'), "the failure was not said");
    assert(shows("Second chat"), "the chat that failed lost its name");
    assert(document.querySelector("#main form")!.inert, "the chat that failed takes a message");
    down = false;
    window.dispatchEvent(new Event("online"));
    await wait(() => shows("Reply in b") && !document.querySelector('#main [role="alert"]'), "the chat did not load when the connection came back");
    row("First chat")!.click();
    await wait(() => shows("Reply in a"), "the next chat did not open");
    down = true;
    row("Second chat")!.click();
    await wait(() => document.querySelector('#main [role="alert"]') && shows("Reply in b"), "what was already read went away");
    row("First chat")!.click();
    await wait(() => shows("Reply in a"), "a failed chat kept another from showing");
    down = false;
    row("Removed chat")!.click();
    await wait(() => shows("Good ") && !row("Removed chat"), "a removed chat did not lead to the home page");
    assert(!document.querySelector('#main [role="alert"]') && !shows("no longer exists"), "the home page tells of the removed chat");
    assert(!document.querySelector("#main form")!.inert && visited.at(-1) === "/", "the page did not go home");
  },
  async firstReply() {
    const encoder = new TextEncoder();
    // The page's own file stays what is open: only the query of an address counts here.
    const change = history.replaceState.bind(history);
    history.pushState = history.replaceState = (state, _title, url) => {
      change(state, "", location.pathname + new URL(String(url), "https://a.example").search);
    };
    const at = () => new URLSearchParams(location.search).get("chat");
    const status = { state: "up", busy: 0, slots: 1, queue: 0, ui_build: "" };
    let say = (_event: Record<string, unknown>) => {};
    let end = noop;
    let request = "";
    globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/me")) return Response.json({ ...member, status });
      if (url.includes("/api/send")) {
        ({ request } = JSON.parse(String(init?.body)) as { request: string });
        return new Response(new ReadableStream({
          start(stream) {
            say = (event) => stream.enqueue(encoder.encode(JSON.stringify(event) + "\n"));
            end = () => stream.close();
          },
        }), { headers: { "Content-Type": "application/x-ndjson" } });
      }
      return Response.json({ status, usage: null, subject: "u1" });
    }) as typeof fetch;
    const send = async (words: string) => {
      say = noop;
      const box = document.querySelector<HTMLTextAreaElement>("#main textarea")!;
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(box, words);
      box.dispatchEvent(new Event("input", { bubbles: true }));
      await settle();
      box.form!.requestSubmit();
      await wait(() => say !== noop, "the message was not sent");
    };
    root.render(<App />);
    await wait(() => document.querySelector("#main textarea"), "the page did not load");

    await send("Will it rain?");
    say({ type: "run", seq: 1, chat: "new-one", title: "Rain", started_at: 1700000000, request, message: "Will it rain?" });
    await wait(() => at() === "new-one", "the first reply runs without an address to come back to");
    say({ type: "started", seq: 2, id: "new-one", title: "Rain" });
    say({ type: "error", seq: 3, error: "Fixture failure" });
    end();
    await wait(() => at() === null && document.querySelector<HTMLTextAreaElement>("#main textarea")!.value, "the address of a chat that was not kept stayed");

    // Who left for the home page meanwhile stays there.
    await send("Another one");
    press([...document.querySelectorAll<HTMLElement>("aside button, aside a")].find((el) => el.textContent?.includes("New chat"))!);
    await settle();
    say({ type: "run", seq: 1, chat: "new-two", title: "Another", started_at: 1700000000, request, message: "Another one" });
    say({ type: "started", seq: 2, id: "new-two", title: "Another" });
    await settle();
    assert(at() === null, "a reply in another chat took the address");
  },
  async maintenance() {
    const heading = () => document.querySelector("#main h1")?.textContent;
    const link = () => document.querySelector<HTMLElement>('#main a[href$="/auth/start"]');
    const chat = () => document.querySelector("#main textarea");
    const appearance = () => document.querySelector<HTMLElement>('button[aria-label="Appearance"]')!;
    const inMain = () => document.querySelector("#main")!.contains(document.activeElement);
    const site = standIn();

    // Signed out.
    site.closed = true;
    root.render(<App key="visitor" />);
    await wait(() => heading() === "Jarvis is under maintenance", "a visitor was not told of the maintenance");
    assert(!link(), "the maintenance screen asks for a sign-in");
    site.closed = false;
    await site.check();
    await wait(link, "the end of maintenance was not noticed");
    link()!.focus();
    site.reachable = false;
    await site.check();
    await wait(() => heading() === "Jarvis is under maintenance", "a server that is gone still offers a sign-in");
    assert(inMain(), "the focus fell out of the page with the sign-in");
    site.reachable = true;
    document.dispatchEvent(new Event("visibilitychange"));
    await wait(link, "coming back to the tab did not look again");
    site.closed = true;
    await site.check();
    await wait(() => !link(), "the sign-in stayed up under maintenance");
    // An owner signs in in another tab while this one is asking: what it hears of the visitor comes too late.
    const answerVisitor = site.holdNext();
    await site.check();
    await wait(() => site.held, "the check did not ask who is here");
    site.person = { ...member, owner: true };
    window.dispatchEvent(new Event("online"));
    await wait(chat, "an owner who signed in in another tab was not let in");
    answerVisitor();
    await settle();
    assert(chat(), "an answer about the visitor closed the owner's page");

    // Signed in, with the focus on the only control the screen has.
    site.person = member;
    root.render(<App key="member" />);
    await wait(() => heading() === "Jarvis is under maintenance", "someone signed in was not told of the maintenance");
    appearance().focus();
    const answerLate = site.holdNext();
    await site.check();
    await wait(() => site.held, "the check did not ask who is here");
    site.closed = false;
    window.dispatchEvent(new Event("online"));
    await wait(chat, "a check without an answer kept the page closed");
    assert(inMain(), "the focus fell out of the page when Jarvis opened");
    answerLate();
    await settle();
    assert(chat(), "an answer from before the opening closed the page again");

    // A failure that is not maintenance goes away by itself too.
    site.failing = true;
    root.render(<App key="failing" />);
    await wait(() => heading() === "Jarvis Chat couldn’t load", "a failed start was not named as one");
    site.failing = false;
    await site.check();
    await wait(chat, "the page did not recover from a failed start");
  },
  async terms() {
    const alert = () => document.querySelector('#main [role="alert"]');
    const agree = () => document.querySelector<HTMLButtonElement>('#main button[type="submit"]')!;
    const site = standIn();
    site.person = { ...member, consented: false };
    root.render(<App />);
    await wait(agree, "the terms were not shown");
    document.querySelector<HTMLButtonElement>('[role="checkbox"]')!.click();
    await wait(() => !agree().disabled, "not ready to accept");
    site.reachable = false;
    press(agree());
    await wait(alert, "a refused acceptance was not named as one");
    site.reachable = site.closed = true;
    await site.check();
    await wait(() => !agree(), "the terms stayed up under maintenance");
    site.closed = false;
    await site.check();
    await wait(agree, "the terms did not come back");
    assert(!alert(), "a failure from before the maintenance is still shown");
    press(agree());
    await wait(() => document.querySelector("#main textarea"), "accepting the terms did not open Jarvis");
    assert(document.activeElement!.id === "main", "the focus fell out of the page with the terms");
  },
  async noAccess() {
    const site = standIn();
    root.render(<App />);
    await wait(() => button("Use another account"), "an account without access was not told so");
    press(button("Use another account"));
    await wait(() => document.querySelector('#main a[href$="/auth/start"]'), "no way to use another account");
    assert(site.visited.at(-1) === "/", "a reload would turn the next account away too");
    assert(document.activeElement!.id === "main", "the focus fell out of the page with the button");
  },
};

Object.assign(window, {
  exercise: async () => {
    const key = new URLSearchParams(location.search).get("case") as keyof typeof tests;
    await tests[key]();
    return key + " passed";
  },
});
