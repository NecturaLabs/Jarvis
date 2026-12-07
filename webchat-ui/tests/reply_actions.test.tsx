import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { ReplyActions } from "../src/components/ReplyActions";
import type { ChatMessage } from "../src/types";

test("reply actions are icon-only, named, and expose playback state", () => {
  const render = (playing: boolean, loading: boolean, audio = true) =>
    renderToStaticMarkup(<ReplyActions label="Reply actions" copied={false} onCopy={() => {}}
      playing={playing} loading={loading} onPlay={audio ? () => {} : undefined} />);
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

test("the header and the labeled timing row get controls, not the response text", async () => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, "document");
  const { MessageRow } = await (async () => {
    Object.defineProperty(globalThis, "document", { value: { querySelector: () => null }, configurable: true });
    try {
      return await import("../src/components/ChatView");
    } finally {
      if (previous) Object.defineProperty(globalThis, "document", previous);
      else Reflect.deleteProperty(globalThis, "document");
    }
  })();
  const render = (overrides: Partial<ChatMessage> = {}) => renderToStaticMarkup(
    <MessageRow msg={{
      id: "reply", role: "assistant", turn: 0, content: "Opening line.",
      timings: { reply_s: 2.4, tps: 91.2 }, ...overrides,
    }} assistantName="Jarvis" speechEnabled responseMode="streamed" reduceMotion
      isPlaying={false} isLoadingAudio={false} onTogglePlay={() => {}}
      onDismissNote={() => {}} onOpenLightbox={() => {}} onExpandVisual={() => {}} />,
  );
  const output = render();
  const top = output.indexOf("Reply header actions");
  const answer = output.indexOf("Opening line.");
  const time = output.indexOf("Done in ");
  const bottom = output.indexOf("Reply timing actions");
  expect(top).toBeGreaterThan(output.indexOf("Jarvis"));
  expect(top).toBeLessThan(answer);
  expect(answer).toBeLessThan(time);
  expect(time).toBeLessThan(bottom);
  expect(output).toContain("Done in 2.4s · 91.2\u00a0TPS");
  expect(output.match(/aria-label="Copy reply"/g)).toHaveLength(2);
  expect(output.match(/role="status"/g)).toHaveLength(1);
  expect(render({ timings: undefined })).not.toContain("Reply timing actions");
  expect(render({ streaming: true })).not.toContain("Copy reply");
});

test("the composer's status is for screen readers only, never a visible label", async () => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, "document");
  Object.defineProperty(globalThis, "document", { value: { querySelector: () => null }, configurable: true });
  try {
    const { ComposerStatus } = await import("../src/components/ChatView");
    for (const text of ["Searching Reddit…", "Copied last reply.", ""]) {
      expect(renderToStaticMarkup(<ComposerStatus text={text} />)).toBe(
        `<span role="status" class="sr-only">${text}</span>`,
      );
    }
  } finally {
    if (previous) Object.defineProperty(globalThis, "document", previous);
    else Reflect.deleteProperty(globalThis, "document");
  }
});
