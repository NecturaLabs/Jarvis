import { expect, test } from "bun:test";
import { folderEntries, PreviewCache } from "../src/lib/fileBrowser";

const rows = [
  { name: "Plan 10.md", path: "Plan 10.md", kind: "file", size: 50, mtime: 100 },
  { name: "plan 2.md", path: "plan 2.md", kind: "file", size: 10, mtime: 200 },
  { name: "notes", path: "notes", kind: "dir", size: 0, mtime: 50 },
] as const;

test("local folder filtering and sorting preserve the server listing", () => {
  expect(folderEntries(rows, "", "name")).toEqual([rows[2], rows[1], rows[0]]);
  expect(folderEntries(rows, " PLAN ", "size")).toEqual([rows[0], rows[1]]);
  expect(folderEntries(rows, ".md", "recent")).toEqual([rows[1], rows[0]]);
  expect(folderEntries(rows, "missing", "name")).toEqual([]);
});

test("quick preview only reuses content for the listed revision", () => {
  const cache = new PreviewCache();
  const file = { ...rows[0], revision: "one", content: "draft", binary: false, truncated: false };
  cache.put(file);
  expect(cache.get(file.path, "one")).toBe(file);
  expect(cache.get(file.path, "two")).toBeUndefined();
  expect(cache.get(file.path, undefined)).toBeUndefined();
  cache.clear();
  expect(cache.get(file.path, "one")).toBeUndefined();
});

test("the root always includes one Artifacts folder, pinned across sort orders", () => {
  const real = { path: "artifacts", name: "artifacts", kind: "dir", size: 10, mtime: 123 } as const;
  const other = { ...real, name: "A", path: "A", mtime: 234 };
  for (const sort of ["name", "size", "recent"] as const) {
    const items = folderEntries([other, real], "", sort, true);
    expect(items.map(entry => entry.name)).toEqual(["Artifacts", "A"]);
    expect(items[0].mtime).toBe(123);
    expect(folderEntries([], "", sort, true)[0].path).toBe("artifacts");
  }
  expect(folderEntries([], "", "name", false)).toHaveLength(0);
  expect(folderEntries([], "missing", "name", true)).toHaveLength(0);
});

test("Largest uses folder contents and keeps Artifacts pinned", () => {
  const alphabetic = { ...rows[2], name: "A", path: "A", totals: { files: 1, bytes: 10 } };
  const large = { ...rows[2], totals: { files: 3, bytes: 200 } };
  const result = folderEntries([alphabetic, large], "", "size", true);
  expect(result.map(entry => entry.name)).toEqual(["Artifacts", "notes", "A"]);
});
