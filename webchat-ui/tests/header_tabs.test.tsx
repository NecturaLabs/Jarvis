import { describe, expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { Tabs, TabsList, TabsTrigger } from "../src/components/ui/tabs";

describe("the header's view tabs", () => {
  test("name no panel the page never shows", () => {
    const html = renderToStaticMarkup(
      <Tabs value="chat">
        <TabsList aria-label="Workspace view">
          <TabsTrigger value="chat">Chat</TabsTrigger>
          <TabsTrigger value="memory">Memory</TabsTrigger>
        </TabsList>
      </Tabs>,
    );
    expect(html).toContain('role="tab"');
    expect(html).not.toContain("aria-controls");
  });

  test("still name a panel the caller passes", () => {
    const html = renderToStaticMarkup(
      <Tabs value="chat">
        <TabsList aria-label="Workspace view">
          <TabsTrigger value="chat" aria-controls="main">Chat</TabsTrigger>
        </TabsList>
      </Tabs>,
    );
    expect(html).toContain('aria-controls="main"');
  });
});

test("each tab paints its own selection when type or container width changes", () => {
  const html = renderToStaticMarkup(
    <Tabs value="files">
      <TabsList>
        <TabsTrigger value="chat">Chat</TabsTrigger>
        <TabsTrigger value="files">Files</TabsTrigger>
      </TabsList>
    </Tabs>,
  );
  expect(html.match(/data-\[state=active\]:bg-elevated/g)).toHaveLength(2);
});
