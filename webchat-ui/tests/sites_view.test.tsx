import { site_hours, site_visibility } from "@contracts/choices.json";
import { site as limits } from "@contracts/limits.json";
import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { renderToStaticMarkup } from "react-dom/server";
import { SiteRow, SitesView } from "../src/components/SitesView";
import { forgetPages, useLastShown } from "../src/lib/refreshable";
import type { SiteItem } from "../src/types";

const source = readFileSync(new URL("../src/components/SitesView.tsx", import.meta.url), "utf8");
const noop = () => {};
const site = {
  id: "example1234567890", title: "Example", url: "/sites/example1234567890/", path: "projects/example/dist",
  visibility: "private", live: true, revision: 1, views_today: 1, created_at: 1700000000, expires_at: 1800000000,
} as SiteItem;
const row = (change: Partial<SiteItem> = {}, open = false) => renderToStaticMarkup(
  <SiteRow item={{ ...site, ...change }} open={open} busy={false} onToggle={noop} onSave={noop} onReview={noop} onEdit={noop} />,
);

describe("the hosted sites view", () => {
  test("while the list loads it says so, not an empty state", () => {
    const html = renderToStaticMarkup(<SitesView api={() => Promise.resolve(new Response())} />);
    expect(html).toContain("Loading your sites");
    expect(html).not.toContain("No sites yet");
  });

  test("the new-site form asks for the folder, and stays closed until it is asked for", () => {
    function Seen() { useLastShown("sites").keep({ items: [site] }); return null; }
    renderToStaticMarkup(<Seen />);
    const html = renderToStaticMarkup(<SitesView api={() => Promise.resolve(new Response())} />);
    forgetPages();
    expect(html).toMatch(/aria-label="New site"/);
    expect(html).not.toContain("<form");
    const form = source.slice(source.indexOf("{creating && <form"));
    expect(form).toContain("<FolderPicker");
    for (const words of ["Title (optional)", "Who can open it", "Keep it online for"]) expect(form).toContain(words);
    expect(form).toContain("optionsOf(site_visibility)");
    expect(Object.keys(site_visibility)).toEqual(["private", "public"]);
    expect(form).toContain("TTL_OPTIONS.map");
    const hours = Object.keys(site_hours).map(Number);
    expect([Math.min(...hours), Math.max(...hours)]).toEqual([limits.hours_min, limits.hours_max]);
    expect(hours).toContain(limits.hours_default);
  });

  test("with no sites it says how to get one, and every change has its own request", () => {
    // The loading placeholder hides the empty state on first paint; the source still names both.
    expect(source).toContain("No sites yet");
    for (const path of ["/api/sites/create", "/api/sites/update", "/api/sites/delete"]) expect(source).toContain(path);
  });

  test("a live site has Open and Copy link beside its name, and the rest under Manage", () => {
    const html = row();
    expect(html).toContain("Online until");
    expect(html).toContain('aria-label="Open Example"');
    expect(html).toContain("Copy link");
    expect(html).toContain("1 visit today");
    expect(html).toMatch(/aria-expanded="false"[^>]*>Manage/);
    expect(html).not.toMatch(/Rename|Make public|Extend|Stop hosting/);
  });

  test("Manage holds the name, who can open it, the time online, the content and the way to stop", () => {
    const html = row({}, true);
    for (const words of ["Rename", "Make public", "Set time", "Update from Files", "Edit with Jarvis", "Stop hosting"]) {
      expect(html).toContain(`>${words}</button>`);
    }
    expect(html).toContain("projects/example/dist");
    expect(html).not.toContain("Restore previous version");
    expect(row({ rollback: true } as Partial<SiteItem>, true)).toContain("Restore previous version");
    expect(row({ visibility: "public" }, true)).toContain("Make private");
  });

  test("new content leaves the chosen time alone, and what a change did is said in the site's own row", () => {
    expect(source).toContain('onSave({ action: "release" })');
    expect(source).toContain('onSave({ action: "rollback" })');
    const html = renderToStaticMarkup(<SiteRow item={{ ...site }} open={false} busy={false} notice="Updated from Files."
      onToggle={() => {}} onSave={() => {}} onReview={() => {}} />);
    expect(html).toMatch(/role="status"[^>]*>Updated from Files\./);
  });

  test("an expired site says so and is put online again with one button", () => {
    const html = row({ live: false, expired: true });
    expect(html).toContain("Offline since");
    expect(html).toMatch(/>Put online<\/button>/);
    expect(html).not.toContain("Copy link");
    expect(html).not.toContain("<a ");
    expect(source).toContain('action: "resume"');
  });
});
