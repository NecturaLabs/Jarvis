/** Disposable browser fixture. Bundle with Bun and load beside the shipped chat.css. */
import { ArtifactsView } from "../src/components/ArtifactsView";
import { createRoot } from "react-dom/client";
import { HostedResult, SitesView } from "../src/components/SitesView";

let rows: Record<string, unknown>[] = [];
const api = async (path: string, body?: unknown) => {
  const change = body as Record<string, unknown>;
  const artifact = { path: "artifacts/research/note.md", name: "note.md", kind: "markdown",
    revision: "v1", size: 10, share: { mode: "private", whitelist: [], title: "Note" } };
  if (path === "/api/artifacts/create") return Response.json(artifact);
  if (path.startsWith("/api/artifact?")) return Response.json({
    ...artifact, content: "# New note", binary: false, truncated: false,
  });
  if (path.startsWith("/api/files")) {
    return Response.json({ entries: path.includes("?") ? [{name:"index.html",kind:"file"}] : [{name:"demo",kind:"dir",path:"demo"}] });
  }
  if (path.endsWith("create")) rows = [{ id:"example1234567890", url:"/sites/example1234567890/", views_today:0,
    created_at:1700000000, revision:1, live:true, ...change }];
  if (path.endsWith("update")) {
    if (document.body.dataset.fail) throw new Error("Offline");
    rows = [{...rows[0], ...change}];
  }
  if (path.endsWith("delete")) rows = [];
  return Response.json({download:{remaining:0,resets:1900000000},sites:rows, site:rows[0],deleted:!rows.length});
};
Object.defineProperty(navigator,"clipboard",{value:{writeText:async()=>{throw new Error("denied")}}});
const receipt = {url:"/sites/example1234567890/",visibility:"private",revision:1} as const;
const chat = location.search.includes("chat");
if (chat) rows = [{...receipt,live:true}];
createRoot(document.getElementById("root")!).render(
  chat ? <HostedResult receipt={receipt} read={api}/> :
  location.search.includes("artifacts") ? <ArtifactsView api={api} onExpandVisual={()=>{}}/> :
  <SitesView api={api} />
);

// The browser runner awaits this promise after each viewport and theme change.
async function waitFor<T>(read: () => T | undefined): Promise<T> {
  const end = performance.now() + 3000;
  while (performance.now() < end) {
    const value = read();
    if (value) return value;
    await new Promise(requestAnimationFrame);
  }
  throw new Error("Missing expected control or response");
}

function assertVisible(input: HTMLElement) {
  const style = getComputedStyle(input);
  const luminance = (color: string) => {
    const linear = color.match(/\d+/g)!.slice(0,3).map(s => {
      const v = Number(s)/255;
      return v <= .04045 ? v/12.92 : ((v+.055)/1.055)**2.4;
    });
    return .2126*linear[0] + .7152*linear[1] + .0722*linear[2];
  };
  const a = luminance(style.color), b = luminance(style.backgroundColor);
  if ((Math.max(a,b)+.05)/(Math.min(a,b)+.05) < 4.5) throw new Error("Low contrast");
  if (input.getBoundingClientRect().right > innerWidth || input.clientHeight < 38) throw new Error("Clipped field");
}

function button(label: string) {
  return waitFor(() => [...document.querySelectorAll("button")].find(b => b.textContent === label && !b.disabled));
}

function type(input: HTMLInputElement, value: string) {
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value")!.set!.call(input,value);
  input.dispatchEvent(new Event("input", {bubbles:true}));
}

async function exercise() {
  if (chat) {
    const link = await waitFor(() => document.querySelector("a") || undefined);
    if (!link.href.endsWith(receipt.url) || !link.textContent?.includes("private")) throw new Error("Missing hosted result");
    rows = [{...rows[0], visibility:"public", revision:2}];
    window.dispatchEvent(new Event("focus"));
    await waitFor(() => document.querySelector("a")?.textContent?.includes("public"));
    rows = [];
    window.dispatchEvent(new Event("focus"));
    await waitFor(() => document.body.textContent?.includes("This site is offline"));
    if (document.querySelector("a")) throw new Error("Stopped site still advertised");
    return "Chat passed";
  }
  if (location.search.includes("artifacts")) {
    (await button("New artifact")).click();
    const input = await waitFor(() => document.querySelector<HTMLInputElement>("input[required]") || undefined);
    type(input,"בדיקה · Sample");
    assertVisible(input);
    (await button("Cancel")).click();
    (await button("Discard edits")).click();
    (await button("New artifact")).click();
    type(await waitFor(() => document.querySelector<HTMLInputElement>("input[required]") || undefined), "Note");
    const text = document.querySelector("form textarea")!;
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(text, "# New note");
    text.dispatchEvent(new Event("input", {bubbles:true}));
    (await button("Create")).click();
    await waitFor(() => document.body.textContent?.includes("New note"));
    (await button("Edit")).click();
    await waitFor(() => document.querySelector<HTMLTextAreaElement>('[aria-label="Artifact content"]')?.value === "# New note");
    return "Artifacts passed";
  }
  await waitFor(() => document.body.textContent?.includes("No sites yet"));
  (await button("New site")).click();
  const path = await waitFor(() => document.querySelector<HTMLInputElement>("[name=path]") || undefined);
  await waitFor(() => document.activeElement?.getAttribute("aria-label") === "Choose a folder");
  assertVisible(path);
  type(path, "demo");
  type(document.querySelector<HTMLInputElement>("[name=title]")!, "אתר דוגמה · " + "LongTitle".repeat(19));
  await waitFor(() => document.body.textContent?.includes("Entry page found"));
  const create = await button("Create private site");
  create.scrollIntoView({block:"center"});
  if (create.getBoundingClientRect().bottom > innerHeight) throw new Error("Unreachable submit");
  create.click();
  create.click();
  (await button("Copy link")).click();
  await waitFor(() => document.body.textContent?.includes("Copy the selected link manually"));
  const link = document.querySelector<HTMLInputElement>("input[readonly]")!;
  if (!link.value || link.selectionEnd !== link.value.length) throw new Error("Manual copy failed");
  assertVisible(link);
  (await button("Manage")).click();
  document.body.dataset.fail = "true";
  (await button("Make public")).click();
  const publish = () => waitFor(() => [...document.querySelectorAll<HTMLButtonElement>('[role="dialog"] button')].find(b => b.textContent === "Make public"));
  (await publish()).click();
  await waitFor(() => document.body.textContent?.includes("Offline"));
  if (!document.body.textContent?.includes("Only you, while signed in.") || document.querySelectorAll("li").length !== 1)
    throw new Error("Failed mutation changed audience or duplicated rows");
  delete document.body.dataset.fail;
  (await button("Make public")).click();
  (await publish()).click();
  await button("Make private");
  const section = document.querySelector("section")!;
  if (section.scrollWidth > innerWidth || document.documentElement.scrollWidth > innerWidth)
    throw new Error("Horizontal overflow");
  if (!document.body.textContent?.includes("Transfer limit reached")) throw new Error("No quota feedback");
  return "Sites passed";
}

Object.assign(window, { exercise });
