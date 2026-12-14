import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { InstallClient, installCommand } from "../src/components/InstallClient";

test("one command installs CLI and ACP directly from this service", () => {
  const origin = "https://chat.example.org";
  const html = renderToStaticMarkup(<InstallClient origin={origin} />);
  expect(html).toContain("Install CLI &amp; ACP");
  expect(html.match(/aria-label="Copy install command"/g)).toHaveLength(1);
  expect(html).toContain('aria-label="Copy ACP command"');
  expect(html).toContain(">jarvis acp</code>");
  expect(html).toContain('aria-label="Copy CLI command"');
  expect(html).toContain(">jarvis</code>");
  expect(html).toContain("curl -fsSL https://chat.example.org/install.sh | sh");
  expect(html).not.toMatch(/github|uv tool|jarvis login|--yolo|install\.ps1/);
  expect(installCommand(origin, true)).toBe("irm https://chat.example.org/install.ps1 | iex");
});

test("never offer a missing or unsafe installer", () => {
  for (const url of ["", "javascript:bad", "http://example.org", "https://a;bad", "https://a/x?t=bad"]) {
    expect(renderToStaticMarkup(<InstallClient origin={url} />)).toBe("");
  }
});

test("installation is a desktop sidebar view, separate from chat and mobile navigation", async () => {
  const src = (path: string) => Bun.file(new URL("../src/" + path, import.meta.url)).text();
  expect(await src("components/ChatView.tsx")).not.toContain("InstallClient");
  expect(await src("components/MobileNav.tsx")).not.toContain("install");
  expect(await src("components/Sidebar.tsx")).toContain("CLI &amp; ACP");
  expect(await src("App.tsx")).toContain('activeView === "install"');
});
