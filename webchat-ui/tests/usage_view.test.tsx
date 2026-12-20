import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { Sidebar } from "../src/components/Sidebar";
import { UsageView } from "../src/components/UsageView";

function sidebar(owner: boolean, local = false) {
  const noop = () => {};
  return renderToStaticMarkup(
    <Sidebar
      profile={{ name: "Example", subject: "example", owner, local, sandbox: true }}
      chats={[]} busy={false} drawerOpen theme="system"
      usageActive onOpenUsage={noop} onCloseDrawer={noop} onNewChat={noop}
      onOpenChat={noop} onRequestRenameChat={noop} onRequestDeleteChats={noop}
      onOpenSettings={noop} onOpenConnections={noop} onOpenWhitelist={noop}
      onOpenAccessibility={noop} onOpenDiagnostics={noop} onCycleTheme={noop} onLogout={noop}
    />,
  );
}

test("Usage is a current sidebar destination for testers and owners, outside Whitelist", () => {
  for (const owner of [false, true]) {
    const html = sidebar(owner);
    expect(html).toMatch(/<button[^>]*aria-current="page"[^>]*>[^]*?Usage<\/span>/);
    expect(html.includes(">Whitelist</span>")).toBe(owner);
  }
  expect(sidebar(true, true)).not.toContain(">Usage</span>");
});

test("only owners get account management and testers see their own limits", () => {
  const tester = renderToStaticMarkup(<UsageView owner={false} />);
  expect(tester).toContain("Your limits");
  expect(tester).not.toContain("Account limits");
  const owner = renderToStaticMarkup(<UsageView owner />);
  expect(owner).toContain("Account limits");
  expect(owner).not.toContain("Your limits");
});

test("Usage opens directly from the sidebar, outside settings and whitelist dialogs", async () => {
  const source = (path: string) => Bun.file(new URL("../src/" + path, import.meta.url)).text();
  expect(await source("components/Dialogs.tsx")).not.toMatch(/UsageSection|AccountsSection|UsageView/);
  expect(await source("App.tsx")).toContain('changeView("usage")');
});
