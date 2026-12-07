import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { ReplyActions } from "../src/components/ReplyActions";
import { ReplyContent } from "../src/components/ReplyContent";

test("reply actions are icon-only, named, and expose playback state", () => {
  const render = (playing: boolean, loading: boolean, audio = true) =>
    renderToStaticMarkup(<ReplyActions
      content="Answer" playing={playing} loading={loading}
      onPlay={audio ? () => {} : undefined}
    />);
  const ready = render(false, false);
  expect(ready).toContain('aria-label="Copy reply"');
  expect(ready).toContain('aria-label="Play reply aloud"');
  expect(ready).not.toContain(">Copy reply<");
  expect(ready).not.toContain(">Play reply aloud<");
  expect(render(true, false)).toContain('aria-label="Stop reply audio"');
  expect(render(false, true)).toContain('aria-label="Loading reply audio"');
  expect(render(false, true)).toContain('aria-disabled="true"');
  expect(render(false, false, false)).not.toContain("Play reply aloud");
});

test("reply actions belong to the answer, not to Thinking or Activity", () => {
  const output = renderToStaticMarkup(
    <ReplyContent
      content={"Opening line.\n\nLater block."}
      steps={[{ label: "Reading a file", action: "read", status: "done" }]}
      actions={<ReplyActions content="Opening line." playing={false} loading={false} />}
    />,
  );
  expect(output.indexOf("Activity")).toBeLessThan(output.indexOf("reply-body-with-actions"));
  expect(output.indexOf("reply-body-with-actions")).toBeLessThan(output.indexOf("Opening line."));
  expect(output.indexOf("Later block.")).toBeLessThan(output.indexOf("Reply actions"));
  expect(renderToStaticMarkup(<ReplyContent content="Other view without actions" />))
    .not.toContain("reply-body-with-actions");
});
