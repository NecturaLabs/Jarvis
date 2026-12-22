import { expect, test } from "bun:test";
import { highlightLines, lineHighlighter } from "../src/markdown/highlight";

const code = ['"""A docstring', "over two lines", '"""', "def step(value):  # note", "    return value + 1", ""].join("\n");

test("the editor's colours match the whole-file reading after every kind of edit", () => {
  const read = lineHighlighter("python");
  const edits = [code, code + "x = 1", code.replace('"""\ndef', "def"), "", code, code.replace("+ 1", "+ '''\n'''")];
  for (const text of edits) expect(read(text)).toEqual(highlightLines(text, "python"));
});

test("an unedited line keeps its tokens, so it is not drawn again", () => {
  const read = lineHighlighter("python");
  const before = read(code);
  const after = read(code.replace("+ 1", "+ 12"));
  expect(after[3]).toBe(before[3]);
  expect(after[4]).not.toBe(before[4]);
});

test("a dockerfile is read as before", () => {
  expect(lineHighlighter("dockerfile")("FROM a\nRUN b")).toEqual(highlightLines("FROM a\nRUN b", "dockerfile"));
});
