import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { InstallSteps, loginCommand, INSTALL } from "../src/components/InstallClient";

test("CLI and ACP share a client and use the configured gateway origin", () => {
  const html = renderToStaticMarkup(<InstallSteps gateway="https://chat.example.org" />);
  expect(html).toContain("uv tool install");
  expect(INSTALL).toContain("#subdirectory=packages/jarvis");
  expect(html).toContain("jarvis login --server https://chat.example.org");
  expect(html).toContain("jarvis acp");
  expect(html).toContain("stdio");
  expect(html).not.toContain("--yolo");
  expect(loginCommand("https://example.org/path?q=unsafe")).toBe("jarvis login --server https://example.org");
  expect(loginCommand("javascript:bad")).toBe("jarvis login");
  expect(loginCommand("http://example.org")).toBe("jarvis login");
});
