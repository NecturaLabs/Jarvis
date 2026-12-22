import { afterEach, expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { BootFrame } from "../src/components/BootFrame";
import { FilesListSkeleton } from "../src/components/ui/skeleton";
import { allowedView } from "../src/lib/workspaceState";
import { keepShape, readShape, rowsOf } from "../src/lib/shape";

const real = { localStorage: globalThis.localStorage, location: globalThis.location, window: globalThis.window };
function browser(path: string, kept: string | null = null) {
  const store = new Map<string, string>(kept === null ? [] : [["jarvis.shape", kept]]);
  const localStorage = { getItem: (key: string) => store.get(key) ?? null, setItem: (key: string, value: string) => { store.set(key, value); }, removeItem: (key: string) => { store.delete(key); } };
  const location = new URL(`https://jarvis.example${path}`);
  Object.assign(globalThis, { localStorage, location, window: { localStorage, location, matchMedia: () => ({ matches: false }) } });
  return store;
}
afterEach(() => { Object.assign(globalThis, real); });

const boot = () => renderToStaticMarkup(<BootFrame />);
const shape = JSON.stringify({ owner: true, sandbox: true, chats: 2, rows: { files: 4 } });
const count = (html: string, piece: string) => html.split(piece).length - 1;

test("a refresh draws the sidebar, the page's name and its bars before the server answers", () => {
  browser("/?view=files#folder=trips", shape);
  const html = boot();
  for (const words of ["New chat", "Memories", "Whitelist", "Files", "trips", 'placeholder="Search"']) expect(html).toContain(words);
  expect(count(html, "file-entry")).toBe(4);
  expect(html).toContain("inert");
  browser("/?view=artifacts", shape);
  expect(boot().match(/aria-current="page"[^>]*>.*?Files/)).not.toBeNull();
  // The page is there from the first paint: nothing fades in.
  expect(html).not.toContain("skeleton-fade");
});

test("an open chat gets a conversation on its way, and the home page a greeting on its way", () => {
  browser("/?chat=abc", shape);
  expect(boot()).toContain("Loading conversation");
  browser("/", shape);
  const home = boot();
  expect(home).not.toContain("Loading conversation");
  expect(home).toContain("chat-composer");
  expect(home).toContain("Continue a chat");
});

test("a tester's frame has no owner pages", () => {
  browser("/?view=files", JSON.stringify({ owner: false, sandbox: true }));
  expect(boot()).not.toContain("Whitelist");
  // Asked for one by its address, a tester gets the chat, as the app does.
  for (const view of ["usage", "whitelist"]) {
    browser(`/?view=${view}`, JSON.stringify({ owner: false, sandbox: true }));
    expect(boot()).toContain("chat-composer");
  }
});

test("the page an account may open is the same before and after sign-in answers", () => {
  const owner = { owner: true, sandbox: true }, tester = { owner: false, sandbox: true }, local = { owner: true, local: true };
  const open = (who: object, installer = false) => (["files", "artifacts", "sites", "memory", "voices", "usage", "install", "whitelist"] as const)
    .filter(view => allowedView(view, who, installer) === view);
  expect(open(owner, true)).toEqual(["files", "artifacts", "sites", "memory", "voices", "usage", "install", "whitelist"]);
  expect(open(tester)).toEqual(["files", "artifacts", "sites", "memory", "voices"]);
  expect(open(local)).toEqual(["memory", "voices"]);
});

test("an open folder does not take the first folder's row count, and loading is said in words", () => {
  browser("/?view=files#folder=trips", JSON.stringify({ owner: true, sandbox: true, rows: { files: 0 } }));
  const html = boot();
  expect(count(html, "file-entry")).toBe(4);
  expect(html).toContain('<p role="status" class="sr-only">Loading Jarvis Chat</p>');
  expect(renderToStaticMarkup(<FilesListSkeleton />)).toContain('<span class="sr-only">Loading files</span>');
});

test("a browser that was never here gets a plain frame, whatever its storage holds", () => {
  for (const kept of [null, "not json", "7", "null"]) {
    browser("/?view=files", kept);
    expect(boot()).not.toContain("skeleton-block");
  }
});

test("only page and row counts are kept, merged by page, and gone after sign-out", () => {
  const store = browser("/");
  keepShape({ owner: true, chats: 3, rows: { files: 7 } });
  keepShape({ rows: { sites: 0 } });
  expect(readShape()).toMatchObject({ owner: true, sandbox: false, chats: 3, rows: { files: 7, sites: 0 } });
  expect(Object.values(JSON.parse(store.get("jarvis.shape")!)).every(value => typeof value !== "string")).toBe(true);
  expect(rowsOf("sites", 3)).toBe(0);
  expect(rowsOf("memory", 5)).toBe(5);
  keepShape(null);
  expect(readShape()).toBeNull();
});

test("a kept count never draws an endless list", () => {
  browser("/", JSON.stringify({ rows: { files: 5000, sites: -2 }, chats: "many" }));
  expect(count(renderToStaticMarkup(<FilesListSkeleton />), "file-entry")).toBe(12);
  expect(rowsOf("sites", 3)).toBe(3);
  expect(readShape()?.chats).toBeUndefined();
});
