import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { InstallClient, loginCommand } from "../src/components/InstallClient";

test("site offers only the pinned Rust CLI install and sign-in command", () => {
  const html = renderToStaticMarkup(
    <InstallClient origin="https://chat.example.org" gateway="https://api.example.org" />
  );
  expect(html).toContain("Install CLI &amp; ACP");
  expect(html.match(/aria-label="Copy install command"/g)).toHaveLength(1);
  expect(html.match(/aria-label="Copy sign-in command"/g)).toHaveLength(1);
  expect(html).toMatch(/cargo install --locked --git https:\/\/github\.com\/NecturaLabs\/Jarvis\.git --rev [0-9a-f]{40} jarvis-rs/);
  expect(html).toContain("jarvis-rs login --server https://api.example.org");
  expect(html).toContain(">jarvis-rs</span> in your project folder.");
  expect(html).toContain(">jarvis-rs acp</span>");
  expect(html).not.toMatch(/install\.sh|install\.ps1|Python 3\.14|uv tool|jarvis update|jarvis-rs migrate|--yolo/);
  expect(loginCommand("https://api.example.org")).toBe("jarvis-rs login --server https://api.example.org");
});

test("never offer a missing or unsafe installer", () => {
  for (const url of ["", "javascript:bad", "http://example.org", "https://a;bad", "https://a/x?t=bad"]) {
    expect(renderToStaticMarkup(<InstallClient origin={url} gateway="https://api.example.org" />)).toBe("");
    expect(renderToStaticMarkup(<InstallClient origin="https://chat.example.org" gateway={url} />)).toBe("");
    expect(loginCommand(url)).toBe("");
  }
});

test("installation is a desktop sidebar view, separate from chat and mobile navigation", async () => {
  const src = (path: string) => Bun.file(new URL("../src/" + path, import.meta.url)).text();
  expect(await src("components/ChatView.tsx")).not.toContain("InstallClient");
  expect(await src("components/MobileNav.tsx")).not.toContain("install");
  expect(await src("components/Sidebar.tsx")).toContain("CLI &amp; ACP");
  expect(await src("App.tsx")).toContain('activeView === "install"');
});
