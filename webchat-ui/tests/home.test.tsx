import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { greeting, HomeGreeting, HomePanels } from "../src/components/ChatHome";

test("one greeting follows the local clock without exposing email or long names", () => {
  expect(greeting("Sam", 8)).toBe("Good morning, Sam.");
  expect(greeting("Sam", 14)).toBe("Good afternoon, Sam.");
  expect(greeting("Sam", 19)).toBe("Good evening, Sam.");
  expect(greeting("Sam Lee", 12)).toBe("Good afternoon, Sam.");
  expect(greeting("Sam Lee", 18)).toBe("Good evening, Sam.");
  expect(greeting("sam@example.invalid", 8)).toBe("Good morning.");
  expect(greeting("a".repeat(100), 8)).toBe("Good morning.");
  expect(greeting(null, 0)).toBe("Good morning.");
  const html = renderToStaticMarkup(<HomeGreeting name="Sam" />);
  expect(html).toContain("<h2");
  expect(html).not.toContain("<img");
});

const noop = () => {};
const home = (props: Partial<Parameters<typeof HomePanels>[0]>) => renderToStaticMarkup(
  <HomePanels recent={[]} onChat={noop} onShortcut={noop} sandbox local={false} compact={false} {...props} />);

test("the home page offers the last chats, and skips empty or unfinished titles", () => {
  const html = home({ recent: [{ id: "pending", title: "Placeholder", title_pending: true }, { id: "real", title: "Journal" }] });
  expect(html).toContain("Journal");
  expect(html).not.toContain("Placeholder");
  expect(html).toContain("<h3>Continue a chat</h3>");
});

test("quick access shows on a wide screen, with or without chats, and leads only where the profile can go", () => {
  expect(home({})).toMatch(/Quick access.*Files.*Usage and limits/);
  expect(home({})).not.toContain("Continue a chat");
  expect(home({ sandbox: false, local: true })).toMatch(/Appearance/);
  expect(home({ sandbox: false, local: true })).not.toMatch(/Files|Usage/);
});

test("a phone's home page keeps to the chats", () => {
  expect(home({ compact: true, recent: [{ id: "real", title: "Journal" }] })).not.toContain("Quick access");
  expect(home({ compact: true })).toBe("");
});
