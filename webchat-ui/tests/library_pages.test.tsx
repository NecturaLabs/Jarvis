import { expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { renderToStaticMarkup } from "react-dom/server";
import { ArtifactsView } from "../src/components/ArtifactsView";
import { MemoryView } from "../src/components/MemoryView";
import { artifactRows } from "../src/lib/artifactRows";
import { forgetPages, useLastShown } from "../src/lib/refreshable";
import type { ArtifactItem, MemoryItem } from "../src/types";

const item = (name: string, category: ArtifactItem["category"], mtime: number, size: number, title = ""): ArtifactItem => ({
  path: `artifacts/${category}/${name}`, category, name, kind: "markdown", size, mtime,
  share: { id: "", path: "", title, mode: "private", share_url: "", whitelist: [], updated_at: 0 },
});
const items = [
  item("tides.md", "research", 10, 300, "How tides work"),
  item("garden.md", "plans", 30, 100, "Garden plan"),
  item("note-10.md", "notes", 20, 200),
  item("note-9.md", "notes", 20, 200),
];
const names = (...args: Parameters<typeof artifactRows>) => artifactRows(...args).map((row) => row.name);

test("artifacts are listed newest first, and by name among equals", () => {
  expect(names(items, "", "", "recent")).toEqual(["garden.md", "note-9.md", "note-10.md", "tides.md"]);
  expect(names(items, "", "", "size")).toEqual(["tides.md", "note-9.md", "note-10.md", "garden.md"]);
  expect(names(items, "", "", "name")).toEqual(["garden.md", "tides.md", "note-9.md", "note-10.md"]);
});

test("a search reads the title and the file name, within the chosen type", () => {
  expect(names(items, " TIDES ", "", "recent")).toEqual(["tides.md"]);
  expect(names(items, "work", "", "recent")).toEqual(["tides.md"]);
  expect(names(items, "note", "notes", "name")).toEqual(["note-9.md", "note-10.md"]);
  expect(names(items, "note", "plans", "name")).toEqual([]);
});

function Page({ write }: { write?: string }) {
  const { last, keep } = useLastShown<string>("test");
  if (write) keep(write);
  return <p>{last ?? "nothing"}</p>;
}
const page = (write?: string) => renderToStaticMarkup(<Page write={write} />);

test("a page opened again has what it last showed, until the account changes", () => {
  forgetPages();
  expect(page("mine")).toContain("nothing");
  expect(page()).toContain("mine");
  forgetPages();
  expect(page()).toContain("nothing");
});

test("a page still open for the last account cannot write into the next one's", () => {
  forgetPages();
  let late = (_: string) => {};
  function Old() { late = useLastShown<string>("test").keep; return null; }
  renderToStaticMarkup(<Old />);
  forgetPages();
  late("theirs");
  expect(page()).toContain("nothing");
});

test("artifacts say they are loading, and show the last list instead once there is one", () => {
  forgetPages();
  const view = () => renderToStaticMarkup(<ArtifactsView api={async () => new Response()} onExpandVisual={() => {}} />);
  expect(view()).toContain("Loading artifacts");
  expect(view()).not.toContain("No artifacts yet");
  function Seen() { useLastShown<ArtifactItem[]>("artifacts").keep(items); return null; }
  renderToStaticMarkup(<Seen />);
  expect(view()).toContain("Garden plan");
  expect(view()).not.toContain("Loading artifacts");
  forgetPages();
});

const memory: MemoryItem = { id: "a", stamp: "", text: "Likes tea", topics: [], saved: "2026-12-01", changed: "2026-12-01", recalled: 0, outside: false };
const noop = () => {};
const memories = (props: Partial<React.ComponentProps<typeof MemoryView>>) => renderToStaticMarkup(
  <MemoryView items={[memory]} notes={[]} count={1} more={false} query="" loading={false} loaded searching={false} errorText=""
    selectedIds={new Set()} onSearchChange={noop} onSearchImmediate={noop} onReload={noop} onLoadMore={noop} onToggleSelect={noop}
    onToggleSelectAll={noop} onRequestForget={noop} onRequestForgetNote={noop} {...props} />);

test("memories stay on screen while they load again, and give way only to a new search's results", () => {
  expect(memories({ loading: true })).toContain("Likes tea");
  expect(memories({ loading: true })).not.toContain("data-old");
  const searching = memories({ loading: true, searching: true, query: "tea" });
  expect(searching).toContain("Likes tea");
  expect(searching).toContain("data-old");
  expect(memories({ items: [], loading: true, loaded: false })).toContain("Loading memories");
  // A failed first load shows no placeholders, neither for the rows nor for the button.
  expect(memories({ items: [], loaded: false, errorText: "Could not load memories." })).not.toContain("skeleton-block");
  const again = memories({ items: [], loading: true, searching: true, query: "x" });
  expect(again).not.toContain("Nothing about");
  expect(again).toContain("skeleton-block");
});

test("with no artifacts listed, the folder can still be opened", () => {
  forgetPages();
  function Seen() { useLastShown<ArtifactItem[]>("artifacts").keep([]); return null; }
  renderToStaticMarkup(<Seen />);
  const view = (hasSourceFolder: boolean) => renderToStaticMarkup(
    <ArtifactsView api={async () => new Response()} onExpandVisual={noop} onBrowse={noop} hasSourceFolder={hasSourceFolder} />);
  expect(view(true)).toContain("No artifacts yet");
  expect(view(true)).toContain("Open as folder");
  expect(view(false)).not.toContain("Open as folder");
  forgetPages();
});

test("a change of account drops every page and folder kept for the last one", () => {
  const app = readFileSync(new URL("../src/App.tsx", import.meta.url), "utf8");
  const from = app.indexOf("nextSubj !== activeSubjectRef.current");
  const reset = app.slice(from, app.indexOf('setActiveView("chat")', from));
  for (const dropped of ["previews.clear()", "folders.current.clear()", "forgetPages()", "setDirData(null)"]) expect(reset).toContain(dropped);
});
