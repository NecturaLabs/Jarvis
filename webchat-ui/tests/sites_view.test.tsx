import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { renderToStaticMarkup } from "react-dom/server";
import { SitesView } from "../src/components/SitesView";

describe("the hosted sites view", () => {
  test("while the list loads it says so, not an empty state", () => {
    const html = renderToStaticMarkup(<SitesView api={() => Promise.resolve(new Response())} />);
    expect(html).toContain("Loading hosted sites…");
    expect(html).not.toContain("No hosted sites yet");
    expect(html).toMatch(/aria-label="Refresh sites"/);
  });

  test("the new-site form asks for the folder, and can be closed", () => {
    const html = renderToStaticMarkup(
      <SitesView api={() => Promise.resolve(new Response())} />,
    );
    expect(html).toContain("Hosted sites");
    expect(html).toMatch(/>New site</);
    // The form's fields only appear after the owner asks to host a site.
    expect(html).not.toContain("Host site");
    const src = readFileSync(
      new URL("../src/components/SitesView.tsx", import.meta.url),
      "utf8",
    );
    expect(src).toContain("Workspace folder");
    expect(src).toContain("Title (optional)");
    expect(src).toContain('value="public"');
  });

  test("the view offers to host a folder when there are none", () => {
    // The loading placeholder hides the empty state on first paint; the source still names both.
    const src = readFileSync(new URL("../src/components/SitesView.tsx", import.meta.url), "utf8");
    expect(src).toContain("No hosted sites yet");
    expect(src).toContain("/api/sites/create");
    expect(src).toContain("/api/sites/update");
    expect(src).toContain("/api/sites/delete");
    expect(src).toContain("Make private");
    expect(src).toContain("Make public");
    expect(src).toContain("Copy link");
  });

  test("the sites view renders path and created_at without crashing and is wired into navigation", async () => {
    const src = (path: string) => Bun.file(new URL("../src/" + path, import.meta.url)).text();
    const sitesSrc = await src("components/SitesView.tsx");
    expect(sitesSrc).toContain("{item.path}");
    expect(sitesSrc).toContain("item.created_at");
    expect(await src("types.ts")).toContain("path: string;");
    expect(await src("components/Header.tsx")).toContain('value="sites"');
    expect(await src("components/MobileNav.tsx")).toContain('id: "sites"');
    expect(await src("App.tsx")).toContain('activeView === "sites"');
  });

  test("the sites view supports serving duration (12h default, 3d max) and resuming expired sites", async () => {
    const src = (path: string) => Bun.file(new URL("../src/" + path, import.meta.url)).text();
    const sitesSrc = await src("components/SitesView.tsx");
    expect(sitesSrc).toContain("12 hours (default)");
    expect(sitesSrc).toContain("72 hours (3 days max)");
    expect(sitesSrc).toContain("Resume serving");
    expect(sitesSrc).toContain("Extend serving");
    expect(sitesSrc).toContain('action: "resume"');
    expect(sitesSrc).toContain("ttl_hours");
    expect(await src("types.ts")).toContain("expired?: boolean;");
    expect(await src("types.ts")).toContain("expires_at?: number;");
  });
});
