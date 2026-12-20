import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { Header } from "../src/components/Header";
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
      onOpenSettings={noop} onOpenConnections={noop}
      onOpenAccessibility={noop} onOpenDiagnostics={noop} onCycleTheme={noop} onLogout={noop}
    />,
  );
}

test("only the personal Usage page remains in the sidebar", () => {
  expect(sidebar(false)).toMatch(/<button[^>]*aria-current="page"[^>]*>[^]*?Usage<\/span>/);
  for (const html of [sidebar(true), sidebar(true, true), sidebar(false, true)]) {
    expect(html).not.toContain(">Usage</span>");
    expect(html).not.toContain(">Whitelist</span>");
  }
});

test("top navigation has both owner destinations only for signed-in owners", () => {
  const noop = () => {};
  for (const [owner, local] of [[true, false], [true, true], [false, false]]) {
    const html = renderToStaticMarkup(<Header profile={{ name:"Sam", subject:"sample", owner, local }}
      activeView="whitelist" heading="Whitelist" status={null} fileActionsRef={null}
      hasConversation={false} drawerOpen={false} onToggleDrawer={noop} onChangeView={noop}
      onOpenMobileOptions={noop} onNewChat={noop} />);
    for (const label of ["Whitelist", "Usage"]) {
      expect(html.includes(">" + label + "</span>")).toBe(owner && !local);
    }
  }
});

test("only owners get account management and testers see their own limits", () => {
  const tester = renderToStaticMarkup(<UsageView owner={false} />);
  expect(tester).toContain("Your limits");
  expect(tester).not.toContain("Account limits");
  const owner = renderToStaticMarkup(<UsageView owner />);
  expect(owner).toContain("Account limits");
  expect(owner).not.toContain("Your limits");
});

test("Personal Usage opens from the sidebar outside settings", async () => {
  const source = (path: string) => Bun.file(new URL("../src/" + path, import.meta.url)).text();
  expect(await source("components/Dialogs.tsx")).not.toMatch(/UsageSection|AccountsSection|UsageView/);
  expect(await source("App.tsx")).toContain('changeView("usage")');
});

test("unlimited usage has four regular empty meters and no reset", async () => {
  const { UsageBars } = await import("../src/components/UsageView");
  const reading = { used: 42000, limit: null, resets: 2000000000 };
  const html = renderToStaticMarkup(<UsageBars now={1000000000} usage={{
    tier:"T0", paused:false, five_hours:reading, week:reading, upload:reading, download:reading,
  }} />);
  expect(html.match(/aria-valuenow="0"/g)).toHaveLength(4);
  expect(html.match(/no limit/g)).toHaveLength(4);
  expect(html).not.toMatch(/∞|resets/i);
});
