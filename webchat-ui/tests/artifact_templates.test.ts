import { expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { renderArtifact } from "../src/artifacts/render";

for (const kind of ["report", "plan"] as const) {
  test(`${kind} ships the current React output as a standalone document`, () => {
    const read = (file: string) => readFileSync(new URL(file, import.meta.url), "utf8");
    const html = renderArtifact(kind, file => read(`../src/artifacts/${file}`));
    expect(html).toEqual(read(`../../packages/jarvis/src/jarvis/prompts/templates/artifact-${kind}.html`));
    expect(html.startsWith("<!doctype html>")).toBe(true);
    expect(html).toMatch(/<title>[^<]+ · (Research report|Implementation plan)<\/title>/);
    expect(Buffer.byteLength(html)).toBeLessThan(240 * 1024);
    expect(html).not.toMatch(/https?:\/\/|localStorage|sessionStorage|<script[^>]+src=|<link\b/i);
    for (const marker of ['<nav id="sections" aria-label=', "#0f1012", "#151619", "<pre", "<code", kind === "plan" ? 'class="type"' : 'class="str"']) {
      expect(html).toContain(marker);
    }
    const ids = [...html.matchAll(/ id="([^"]+)"/g)].map(match => match[1]);
    expect(new Set(ids).size).toBe(ids.length);
    for (const [, id] of html.matchAll(/href="#([^"]+)"/g)) expect(ids).toContain(id);
    const nav = html.match(/<nav\b[^>]*>([\s\S]*?)<\/nav>/)![1];
    const targets = [...nav.matchAll(/href="#([^"]+)"/g)].map(match => match[1]);
    expect(targets).toEqual([...html.matchAll(/<section [^>]*id="([^"]+)"/g)].map(match => match[1]));
    expect(targets.length).toBeGreaterThan(1);
  });
}
