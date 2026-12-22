import { expect, test } from "bun:test";
import { wordlessName } from "../wordless-names";

test("short names are all different and never spell a word", () => {
  const names = Array.from({ length: 60_000 }, (_, n) => wordlessName(n));
  expect(new Set(names).size).toBe(names.length);
  expect(names.filter((name) => !/^([A-Za-z$_]|[A-Za-z][A-Za-z0-9]*[0-9])$/.test(name))).toEqual([]);
  expect([names[0], names[53], names[54]].map((name) => name.length)).toEqual([1, 1, 2]);
  expect(names[59_999]).toHaveLength(4);
});
