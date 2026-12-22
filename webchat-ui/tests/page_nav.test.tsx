import { describe, expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { Header } from "../src/components/Header";
import { PageNav } from "../src/components/PageNav";
import { Sidebar } from "../src/components/Sidebar";
import { settingsTabsFor } from "../src/components/SettingsDialog";
import { readFlag, writeFlag } from "../src/lib/preferences";
import type { ActiveView, Profile } from "../src/types";

const noop = () => {};
const owner = { owner: true, sandbox: true } as Profile;
const tester = { owner: false, sandbox: true } as Profile;
const local = { owner: true, local: true, sandbox: false } as Profile;

const nav = (profile: Profile, activeView: ActiveView = "chat") => renderToStaticMarkup(
  <PageNav profile={profile} activeView={activeView} onChangeView={noop} />,
);
const names = (html: string) => [...html.matchAll(/<a [^]*?<\/svg>([^<]+)<\/a>/g)].map((m) => m[1]);

describe("the pages in the sidebar", () => {
  test("list administration only for a signed-in owner", () => {
    expect(names(nav(owner))).toEqual(["Files", "Sites", "Memories", "Speech", "Whitelist", "Usage"]);
    expect(names(nav(tester))).toEqual(["Files", "Sites", "Memories", "Speech"]);
    expect(names(nav(local))).toEqual(["Memories", "Speech"]);
  });

  test("are links, so a page opens in a new tab, and name no tab panel that is not there", () => {
    const html = nav(owner);
    for (const view of ["files", "sites", "memory", "speech", "whitelist", "usage"]) {
      expect(html).toContain(`href="/?view=${view}"`);
    }
    expect(html).not.toContain('role="tab"');
  });

  test("mark only the page on screen as current", () => {
    const html = nav(owner, "memory");
    expect(html.match(/aria-current="page"/g)).toHaveLength(1);
    expect(html).toMatch(/href="\/\?view=memory" aria-current="page"/);
    expect(nav(owner)).not.toContain("aria-current");
  });

  test("come before the chats, in the sidebar the phone's menu opens too", () => {
    const html = renderToStaticMarkup(<Sidebar profile={{ ...tester, name: "Example", subject: "example" }}
      activeView="files" onChangeView={noop} chats={[{ id: "a", title: "Journal" }]} busy={false} drawerOpen hidden={false} onHide={noop}
      onCloseDrawer={noop} onNewChat={noop} onOpenChat={noop} onRequestRenameChat={noop}
      onRequestDeleteChats={noop} onOpenSettings={noop} onLogout={noop} />);
    expect(html).toContain('aria-label="Pages"');
    expect(html.indexOf('aria-label="Pages"')).toBeLessThan(html.indexOf("Journal"));
  });
});

describe("the bar over a page", () => {
  const bar = (props: Partial<React.ComponentProps<typeof Header>> = {}) => renderToStaticMarkup(
    <Header heading="Export" pageActionsRef={null} inChat wide={false} drawerOpen={false} sidebarHidden={false}
      onToggleDrawer={noop} onOpenOptions={noop} {...props} />,
  );

  test("holds the menu, the name, the chat's options and New chat, and no navigation", () => {
    const html = bar({ onNewChat: noop });
    expect(html).not.toContain("<nav");
    expect(html).not.toMatch(/refresh|status/i);
    expect([...html.matchAll(/<button[^>]*aria-label="([^"]+)"/g)].map((m) => m[1])).toEqual(["Open menu", "Chat options", "New chat"]);
    // The options are the chat's own: other pages have none.
    expect(bar({ inChat: false })).not.toContain("Chat options");
  });

  test("offers no new chat where there is none to leave", () => {
    expect(bar()).not.toContain('aria-label="New chat"');
  });

  test("says whether the menu is open", () => {
    expect(bar({ drawerOpen: true })).toContain('aria-expanded="true"');
    expect(bar()).toContain('aria-expanded="false"');
  });
});

test("Settings shows a tester their own usage and the owner none, who has the Usage page", () => {
  expect(settingsTabsFor(tester)).toEqual(["account", "personality", "appearance", "chat", "usage", "diagnostics"]);
  expect(settingsTabsFor(owner)).toEqual(["account", "personality", "appearance", "chat", "diagnostics"]);
  expect(settingsTabsFor(local)).toEqual(["account", "appearance", "chat", "diagnostics"]);
});

describe("the hidden sidebar", () => {
  test("is remembered by this browser, and a browser that refuses storage still works", () => {
    const kept = new Map<string, string>();
    const was = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
    const use = (value: unknown) => Object.defineProperty(globalThis, "localStorage", { value, configurable: true });
    try {
      use({ getItem: (k: string) => kept.get(k) ?? null, setItem: (k: string, v: string) => kept.set(k, v), removeItem: (k: string) => kept.delete(k) });
      expect(readFlag("flag")).toBe(false);
      writeFlag("flag", true);
      expect(readFlag("flag")).toBe(true);
      writeFlag("flag", false);
      expect(kept.size).toBe(0);
      use({ getItem() { throw Error("refused"); }, setItem() { throw Error("refused"); }, removeItem() { throw Error("refused"); } });
      expect(readFlag("flag")).toBe(false);
      expect(() => writeFlag("flag", true)).not.toThrow();
    } finally {
      if (was) Object.defineProperty(globalThis, "localStorage", was);
      else Reflect.deleteProperty(globalThis, "localStorage");
    }
  });
});
