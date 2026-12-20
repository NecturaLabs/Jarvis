import { describe, expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { FollowUpQueue } from "../src/components/FollowUpQueue";
import { OtherRunNotice } from "../src/components/OtherRunNotice";

const noop = () => undefined;
const queue = { items: [{ id: "q1", text: "Also add tests" }, { id: "q2", text: "Then update the docs" }], held: false };
const held = { ...queue, held: true };

describe("the composer's queue", () => {
  test("is headed Your next messages and says when it sends", () => {
    const html = renderToStaticMarkup(
      <FollowUpQueue queue={queue} pendingSteers={[]} busy onSend={noop} onEdit={noop} onRemove={noop} />,
    );
    expect(html).toContain("Your next messages");
    expect(html).toContain("Sends when Jarvis finishes");
    expect(html).not.toContain("working");
    expect(html).toContain("Send now");
  });

  test("the other chat's title in the queue's line is cut with an ellipsis, whole in a tooltip", () => {
    const html = renderToStaticMarkup(
      <FollowUpQueue queue={queue} pendingSteers={[]} busy={false} elsewhere="Site rebuild" onSend={noop} onEdit={noop} onRemove={noop} />,
    );
    const text = html.indexOf(">Sends when Jarvis finishes in");
    const line = html.slice(html.lastIndexOf("<p ", text), text);
    expect(line).toContain('title="Sends when Jarvis finishes in Site rebuild"');
    expect(line).toContain("line-clamp-2");
  });

  test("a long run adds how long it has worked", () => {
    const html = renderToStaticMarkup(
      <FollowUpQueue queue={queue} pendingSteers={[]} busy workedSeconds={42 * 60} onSend={noop} onEdit={noop} onRemove={noop} />,
    );
    expect(html).toContain("Sends when Jarvis finishes, working 42 min");
  });

  test("steers stay under their own heading, with the same words as before", () => {
    const html = renderToStaticMarkup(
      <FollowUpQueue queue={queue} pendingSteers={["Shorter please"]} busy onSend={noop} onEdit={noop} onRemove={noop} />,
    );
    expect(html).toContain("Joins at the next step");
    expect(html).toContain("Shorter please");
  });

  test("while the run is in another chat it names that chat and offers no steer", () => {
    const html = renderToStaticMarkup(
      <FollowUpQueue queue={queue} pendingSteers={[]} busy={false} elsewhere="Site rebuild" onSend={noop} onEdit={noop} onRemove={noop} />,
    );
    expect(html).toContain("Sends when Jarvis finishes in Site rebuild");
    expect(html).not.toContain("Steer now");
    expect(html).not.toContain("Send now");
    expect(html).toContain("Edit queued message");
    expect(html).toContain("Remove queued message");
  });

  test("after a failed reply it says it is paused and every message can be sent now", () => {
    const html = renderToStaticMarkup(
      <FollowUpQueue queue={held} pendingSteers={[]} busy={false} onSend={noop} onEdit={noop} onRemove={noop} />,
    );
    expect(html).toContain("Paused: the last reply failed");
    expect(html).not.toContain("Sends when Jarvis finishes");
    expect(html.match(/Send now:/g)?.length).toBe(2);
    expect(html).toContain("Your next messages");
  });

  test("a held queue behind a reply that runs again is no longer paused", () => {
    const html = renderToStaticMarkup(
      <FollowUpQueue queue={held} pendingSteers={[]} busy onSend={noop} onEdit={noop} onRemove={noop} />,
    );
    expect(html).not.toContain("Paused");
    expect(html).toContain("Send now");
  });

  test("a held queue stays paused while another chat runs, and offers no send until it is over", () => {
    const html = renderToStaticMarkup(
      <FollowUpQueue queue={held} pendingSteers={[]} busy={false} elsewhere="Site rebuild" onSend={noop} onEdit={noop} onRemove={noop} />,
    );
    expect(html).toContain("Paused: the last reply failed");
    expect(html).not.toContain("Send now");
  });

  test("nothing waiting shows no list, only the status line a screen reader listens to", () => {
    expect(renderToStaticMarkup(
      <FollowUpQueue queue={{ items: [], held: false }} pendingSteers={[]} busy onSend={noop} onEdit={noop} onRemove={noop} />,
    )).toBe('<p role="status" class="sr-only"></p>');
  });

  test("the status line is on the page whatever is waiting", () => {
    const html = renderToStaticMarkup(
      <FollowUpQueue queue={queue} chatId="c" pendingSteers={[]} busy onSend={noop} onEdit={noop} onRemove={noop} />,
    );
    expect(html).toContain('<p role="status" class="sr-only"></p>');
  });

  test("a long message shows two lines and all of its words in a title, never one clipped line", () => {
    const long = { items: [{ id: "q1", text: "A very long message that the owner wants to read in full" }], held: false };
    const html = renderToStaticMarkup(
      <FollowUpQueue queue={long} pendingSteers={["A long steer"]} busy onSend={noop} onEdit={noop} onRemove={noop} />,
    );
    expect(html).toContain('title="A very long message that the owner wants to read in full"');
    expect(html).toContain("line-clamp-2");
    expect(html).not.toContain("truncate");
  });

  test("below 480 px the actions take a second line of their own", () => {
    const html = renderToStaticMarkup(
      <FollowUpQueue queue={queue} pendingSteers={[]} busy onSend={noop} onEdit={noop} onRemove={noop} />,
    );
    expect(html).toContain("@container");
    expect(html).toContain("@[30rem]:grid-cols-[1.25rem_minmax(0,1fr)_auto]");
    expect(html).toContain("col-start-2");
  });

  test("every row's buttons are findable, and carry the touch size class", () => {
    const html = renderToStaticMarkup(
      <FollowUpQueue queue={queue} pendingSteers={[]} busy onSend={noop} onEdit={noop} onRemove={noop} />,
    );
    expect(html.match(/data-queue-action="remove"/g)).toHaveLength(2);
    expect(html.match(/data-queue-action="edit"/g)).toHaveLength(2);
    expect(html.match(/data-queue-action="send"/g)).toHaveLength(2);
    expect(html.match(/queue-action/g)!.length).toBeGreaterThanOrEqual(6);
  });

  test("an edited message is a text field in its row, in the same place, with Save and Cancel", () => {
    const html = renderToStaticMarkup(
      <FollowUpQueue queue={queue} pendingSteers={[]} busy editing="q2" onSend={noop} onEdit={noop} onRemove={noop} />,
    );
    expect(html).toContain('aria-label="Edit queued message 2"');
    expect(html).toContain(">Then update the docs</textarea>");
    expect(html).toContain('aria-label="Save queued message 2"');
    expect(html).toContain('aria-label="Cancel editing queued message 2"');
    // The other row is untouched, and is still first.
    expect(html.indexOf("Also add tests")).toBeLessThan(html.indexOf("Then update the docs"));
    expect(html).toContain('aria-label="Edit queued message: Also add tests"');
    expect(html).not.toContain('aria-label="Edit queued message: Then update the docs"');
  });

  test("never shares a phrase with the working line", () => {
    const html = renderToStaticMarkup(
      <FollowUpQueue queue={queue} pendingSteers={[]} busy workedSeconds={3600} onSend={noop} onEdit={noop} onRemove={noop} />,
    );
    for (const phrase of ["Waiting for the model", "someone else", "requests ahead", "behind"]) {
      expect(html).not.toContain(phrase);
    }
  });
});

describe("a run in another chat", () => {
  test("says where Jarvis works and for how long, links there and offers Stop", () => {
    const html = renderToStaticMarkup(
      <OtherRunNotice chat="c-9" title="Site rebuild" startedAt={Date.now() - 42 * 60_000} onOpen={noop} onStop={noop} />,
    );
    expect(html).toContain('role="status"');
    expect(html).toContain("Jarvis is working in");
    expect(html).toContain('href="/?chat=c-9"');
    expect(html).toContain(">Site rebuild</a>");
    expect(html).toContain("42 min");
    expect(html).toContain("Stop");
  });

  test("a long title is cut with an ellipsis on one line and kept whole in its tooltip", () => {
    const long = "Queued from phone chat while the other works, long enough to wrap onto lines";
    const html = renderToStaticMarkup(
      <OtherRunNotice chat="c" title={long} startedAt={Date.now()} onOpen={noop} onStop={noop} />,
    );
    const link = html.slice(html.indexOf("<a "), html.indexOf("</a>"));
    expect(link).toContain(`title="${long}"`);
    expect(link).toMatch(/class="[^"]*\btruncate\b/);
  });

  test("an untitled chat is called another chat", () => {
    const html = renderToStaticMarkup(
      <OtherRunNotice chat="c" title="" startedAt={Date.now()} onOpen={noop} onStop={noop} />,
    );
    expect(html).toContain(">another chat</a>");
  });
});

test("a phone keeps the queue controls behind a count until requested", () => {
  const html = renderToStaticMarkup(
    <FollowUpQueue queue={queue} pendingSteers={[]} busy compact onSend={noop} onEdit={noop} onRemove={noop} />,
  );
  expect(html).toContain('aria-expanded="false"');
  expect(html).toContain("2 waiting");
  expect(html).not.toContain("lucide-chevron");
  expect(html).not.toContain('data-queue-action="send"');
});

test("identified steers have the same controls but show their earlier delivery", () => {
  const view = { items: [{ id: "s1", text: "Check dates", kind: "steer" as const }], held: false };
  const html = renderToStaticMarkup(
    <FollowUpQueue queue={view} pendingSteers={[]} busy onSend={noop} onEdit={noop} onRemove={noop} />,
  );
  expect(html).toContain("Joins at the next step");
  expect(html).not.toContain("Sends when Jarvis finishes");
  expect(html).toContain('data-queue-row="s1"');
  for (const action of ["send", "edit", "remove"]) expect(html).toContain(`data-queue-action="${action}"`);
});
