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

test("the home page offers the last chats, and skips empty or unfinished titles", () => {
  const noop = () => {};
  const html = renderToStaticMarkup(<HomePanels recent={[
    {id: "pending", title: "Placeholder", title_pending: true},
    {id: "real", title: "Journal"},
  ]} onChat={noop} />);
  expect(html).toContain("Journal");
  expect(html).not.toContain("Placeholder");
  // Named as the sidebar names them.
  expect(html).toContain("<h3>Recent chats</h3>");
  // The pages are in the sidebar and its drawer; the home page doesn't list them again.
  expect(html).not.toMatch(/Artifacts|Usage|Quick access/);
  expect(renderToStaticMarkup(<HomePanels recent={[]} onChat={noop} />)).toBe("");
});
