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
    expect(html).toContain("Steer now");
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
    expect(html).toContain("Steer now");
  });

  test("a held queue stays paused while another chat runs, and offers no send until it is over", () => {
    const html = renderToStaticMarkup(
      <FollowUpQueue queue={held} pendingSteers={[]} busy={false} elsewhere="Site rebuild" onSend={noop} onEdit={noop} onRemove={noop} />,
    );
    expect(html).toContain("Paused: the last reply failed");
    expect(html).not.toContain("Send now");
  });

  test("nothing waiting shows nothing", () => {
    expect(renderToStaticMarkup(
      <FollowUpQueue queue={{ items: [], held: false }} pendingSteers={[]} busy onSend={noop} onEdit={noop} onRemove={noop} />,
    )).toBe("");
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

  test("an untitled chat is called another chat", () => {
    const html = renderToStaticMarkup(
      <OtherRunNotice chat="c" title="" startedAt={Date.now()} onOpen={noop} onStop={noop} />,
    );
    expect(html).toContain(">another chat</a>");
  });
});
