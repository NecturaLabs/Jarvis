import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { InstallClient, installCommand } from "../src/components/InstallClient";

test("site offers a single native install command and first-run instructions", () => {
  const html = renderToStaticMarkup(
    <InstallClient origin="https://chat.example.org" gateway="https://api.example.org" />
  );
  expect(html).toContain("Install CLI &amp; ACP");
  expect(html.match(/aria-label="Copy install command"/g)).toHaveLength(1);
  expect(html).toContain("https://chat.example.org/install.sh");
  expect(html).toContain(">jarvis</code>");
  expect(html).toContain(">jarvis acp</code>");
  expect(html).toContain("first time");
  expect(html).toContain('<ol aria-label="Installation steps"');
  expect(html).not.toMatch(/sign-in command|login --server|jarvis-rs|cargo install|Python 3.14|uv tool|jarvis update|--yolo/);
  expect(installCommand("https://chat.example.org", true)).toContain("https://chat.example.org/install.ps1");
  expect(installCommand("https://chat.example.org", false)).toContain('curl --disable -fsSL --proto "=https"');
});

test("never offer a missing or unsafe installer", () => {
  for (const url of ["", "javascript:bad", "http://example.org", "https://a;bad", "https://a/x?t=bad"]) {
    expect(renderToStaticMarkup(<InstallClient origin={url} gateway="https://api.example.org" />)).toBe("");
    expect(renderToStaticMarkup(<InstallClient origin="https://chat.example.org" gateway={url} />)).toBe("");
    for (const windows of [true, false]) expect(installCommand(url, windows)).toBe("");
  }
});

test("installation is opened from the account menu, apart from the chat and the list of pages", async () => {
  const src = (path: string) => Bun.file(new URL("../src/" + path, import.meta.url)).text();
  expect(await src("components/ChatView.tsx")).not.toContain("InstallClient");
  expect(await src("components/PageNav.tsx")).not.toContain("install");
  expect(await src("components/Sidebar.tsx")).toContain('label: "CLI & ACP"');
  expect(await src("App.tsx")).toContain('activeView === "install"');
});
