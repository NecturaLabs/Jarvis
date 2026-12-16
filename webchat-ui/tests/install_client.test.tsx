import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { InstallClient, installCommand } from "../src/components/InstallClient";

test("one command installs CLI and ACP directly from this service", () => {
  const origin = "https://chat.example.org";
  const html = renderToStaticMarkup(<InstallClient origin={origin} />);
  expect(html).toContain("Install CLI &amp; ACP");
  expect(html.match(/aria-label="Copy install command"/g)).toHaveLength(1);
  expect(html.match(/aria-label="Copy /g)).toHaveLength(1);
  expect(html).toContain(" in your project folder.");
  expect(html).toContain(">jarvis acp</span>");
  expect(html).not.toContain("argument");
  expect(installCommand(origin, false)).toContain("https://chat.example.org/install.sh");
  expect(html).not.toMatch(/github|uv tool|--yolo|install\.ps1/);
  expect(html).toContain("jarvis login");
  expect(html).toContain("jarvis update");
  expect(html).toContain("MB");
  expect(installCommand(origin, true)).toContain("https://chat.example.org/install.ps1");
  expect(installCommand(origin, true)).toContain("-ErrorAction Stop");
  const command = installCommand(origin, false);
  expect(command).not.toContain("| sh");
  const result = Bun.spawnSync(["/bin/sh", "-c", command.replace("curl ", "false ")]);
  expect(result.exitCode).not.toBe(0);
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

test("the optional Rust install pins the source and uses the site's gateway", () => {
  const render = (gateway: string) => renderToStaticMarkup(
    <InstallClient origin="https://chat.example.org" gateway={gateway} />
  );
  const html = render("https://api.example.org");
  expect(html).toContain("Experimental Rust CLI");
  expect(html).toContain("Copy Rust install command");
  expect(html).toMatch(/cargo install --locked --git https:\/\/github\.com\/NecturaLabs\/Jarvis\.git --rev [0-9a-f]{40} jarvis-rs/);
  expect(html).toContain("jarvis-rs login --server https://api.example.org");
  expect(html).toContain("https://chat.example.org/install.sh");
  expect(html).not.toContain("jarvis-rs migrate");
  expect(render("https://bad.example;echo")).not.toContain("cargo install");
});
