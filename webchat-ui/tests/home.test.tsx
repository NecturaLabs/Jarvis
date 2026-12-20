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

test("home actions use the current profile and skip empty or unfinished titles", () => {
  const noop = () => {};
  const html = renderToStaticMarkup(<HomePanels recent={[
    {id: "pending", title: "Placeholder", title_pending: true},
    {id: "real", title: "Journal"},
  ]} sandbox local={false} onChat={noop} onShortcut={noop} />);
  expect(html).toContain("Journal");
  expect(html).not.toContain("Placeholder");
  expect(html).toContain("Artifacts");
  expect(html).toContain("Usage");
  const local = renderToStaticMarkup(<HomePanels recent={[]} sandbox={false} local onChat={noop} onShortcut={noop} />);
  expect(local).not.toContain("Artifacts");
  expect(local).not.toContain("Usage");
  expect(local).not.toContain("Continue");
});
