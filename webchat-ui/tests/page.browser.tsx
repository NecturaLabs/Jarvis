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
    notice: null, onNoticeHold: noop, statusText: "", contextState: null, liveRun: null, otherRun: null, pendingImages: [], recording: false,
    slashCommands: [], responseMode: "stream", queue: { held: false, items: [] }, effort: "low", reduceMotion: true, voice: { kind: "off" }, wakePhrases: [],
    inputRef: { current: null }, onInputChange: noop, onSubmit: noop, ...props,
  } as unknown as React.ComponentProps<typeof ChatView>;
  root.render(<ChatView {...all} />);
}
const conversation = () => document.querySelector<HTMLElement>('[aria-label="Conversation"]')!;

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
    assert(button("Send answer").closest("[inert]"), "a question can be answered in a chat that did not load");
    assert([...document.querySelectorAll("*")].some((el) => el.textContent?.includes("Then the next thing") && el.closest("[inert]")),
      "a waiting message can be sent from a chat that did not load");
    chat({ messages: [messages[0], question], onAnswer: noop, inputValue: "My own words" });
    await wait(() => button("Send answer") && !button("Send answer").closest("[inert]"), "typing took the question away");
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
    await wait(() => shows("This chat no longer exists."), "a removed chat was not named as one");
    assert(!row("Removed chat"), "a removed chat stayed in the list");
    assert(!document.querySelector("#main form")!.inert && visited.at(-1) === "/", "the page did not go home");
  },
};

Object.assign(window, {
  exercise: async () => {
    const key = new URLSearchParams(location.search).get("case") as keyof typeof tests;
    await tests[key]();
    return key + " passed";
  },
});
