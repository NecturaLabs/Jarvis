import { expect, test } from "bun:test";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import pages from "@contracts/pages.json";
import { renderToStaticMarkup } from "react-dom/server";
import { ArtifactFrame } from "../src/components/ArtifactFrame";

const shown = (revision?: string) =>
  renderToStaticMarkup(<ArtifactFrame path="artifacts/html/a & b.html" revision={revision} title="A page" />);

test("a preview is loaded from its own address, in the version the view holds", () => {
  expect(shown("abc")).toContain('src="/api/artifact/preview?path=artifacts%2Fhtml%2Fa+%26+b.html&amp;revision=abc"');
  expect(shown()).toContain('src="/api/artifact/preview?path=artifacts%2Fhtml%2Fa+%26+b.html"');
  expect(shown()).not.toContain("srcDoc");
});

test("a preview shows placeholders of a text until it is there", () => {
  expect(shown()).toContain("Opening preview");
  expect(shown()).toContain("invisible");
});

test("a document in a frame gets no right that reaches the page around it", () => {
  const rights = /sandbox="([^"]*)"/.exec(shown())?.[1]?.split(" ");
  expect(rights).toEqual(pages.document.rights);
  for (const right of ["allow-same-origin", "allow-top-navigation", "allow-forms", "allow-modals"])
    expect(rights?.some((has) => has.startsWith(right))).toBe(false);
});

test("the scripts of the shipped templates are the ones that may run", () => {
  for (const name of ["report", "plan"]) {
    const html = readFileSync(`${import.meta.dir}/../../packages/jarvis/src/jarvis/prompts/templates/artifact-${name}.html`, "utf8");
    const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((found) => found[1] ?? "");
    expect(scripts).toHaveLength(1);
    for (const script of scripts)
      expect(pages.document.scripts).toContain(`sha256-${createHash("sha256").update(script).digest("base64")}`);
  }
});
