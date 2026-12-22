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

async function loadMessageRow() {
  const previous = Object.getOwnPropertyDescriptor(globalThis, "document");
  Object.defineProperty(globalThis, "document", { value: { querySelector: () => null }, configurable: true });
  try {
    return (await import("../src/components/ChatView")).MessageRow;
  } finally {
    if (previous) Object.defineProperty(globalThis, "document", previous);
    else Reflect.deleteProperty(globalThis, "document");
  }
}

async function renderRow(msg: ChatMessage, asked?: string) {
  const MessageRow = await loadMessageRow();
  return renderToStaticMarkup(
    <MessageRow msg={msg} onLoadSteps={async () => {}} asked={asked} assistantName="Jarvis" speechEnabled responseMode="streamed" reduceMotion
      isPlaying={false} isLoadingAudio={false} onTogglePlay={() => {}}
      onDismissNote={() => {}} onOpenLightbox={() => {}} onExpandVisual={() => {}} />,
  );
}

test("speaker labels precede the bubbles and controls stay below the answer", async () => {
  const reply = (overrides: Partial<ChatMessage> = {}) => renderRow({
    id: "reply", role: "assistant", turn: 0, content: "Opening line.",
    timings: { reply_s: 2.4, tps: 91.2 }, ...overrides,
  });
  const output = await reply();
  const answer = output.indexOf("Opening line.");
  const time = output.indexOf("Done in ");
  const controls = output.indexOf('aria-label="Reply actions"');
  expect(output).not.toContain("mark.svg");
  // Who speaks is told by the layout on screen, and by name to a screen reader.
  expect(output.match(/class="sr-only" translate="no">Jarvis</g)).toHaveLength(1);
  expect(output.indexOf(">Jarvis<")).toBeLessThan(output.indexOf('class="reply-body"'));
  const prompt = await renderRow({ id: "question", role: "user", content: "Question" });
  expect(prompt.match(/class="sr-only">You</g)).toHaveLength(1);
  expect(prompt.indexOf(">You<")).toBeLessThan(prompt.indexOf("user-bubble"));
  const { ReplyContent } = await import("../src/components/ReplyContent");
  const preview = renderToStaticMarkup(<ReplyContent content="File preview" />);
  expect(preview).toContain("File preview");
  expect(preview).not.toContain("reply-body");
  expect(answer).toBeLessThan(controls);
  expect(controls).toBeLessThan(time);
  expect(output).toContain("Done in 2.4s · 91.2\u00a0TPS");
  expect(output.match(/aria-label="Copy reply"/g)).toHaveLength(1);
  expect(output.match(/role="status"/g)).toHaveLength(1);
  // A reply loaded from history has no timing; its controls still sit after it.
  const saved = await reply({ timings: undefined });
  expect(saved).not.toContain("Done in");
  expect(saved.indexOf("Opening line.")).toBeLessThan(saved.indexOf('aria-label="Copy reply"'));
  expect(await reply({ streaming: true })).not.toContain("Copy reply");
});

test("a stopped reply is marked Stopped in its footer, after its controls", async () => {
  const stopped = await renderRow({ id: "r", role: "assistant", turn: 0, content: "Half an answer", stopped: true });
  expect(stopped).toContain("Stopped");
  expect(stopped.indexOf('aria-label="Reply actions"')).toBeLessThan(stopped.indexOf("Stopped"));
  // It reads as a fact about the reply, beside its time, and not as another button.
  expect(stopped).toMatch(/class="reply-metrics [^"]*">(?:(?!<\/div>).)*<span lang="en" dir="ltr">Stopped<\/span>/);
  // On a narrow phone the figures after it may be cut, and it may not.
  const figures = await renderRow({ id: "r", role: "assistant", turn: 0, sent: Date.now(), content: "נעצרתי כאן", stopped: true, timings: { reply_s: 2, tps: 60 } });
  expect(figures.indexOf("נעצר</span>")).toBeGreaterThan(figures.indexOf("<time"));
  expect(figures.indexOf("נעצר</span>")).toBeLessThan(figures.indexOf("TPS"));
  // Stopped after steps only: no words to copy, the mark is still there.
  const quiet = await renderRow({ id: "r", role: "assistant", turn: 0, content: "", stopped: true });
  expect(quiet).toContain("Stopped");
  const finished = await renderRow({ id: "r", role: "assistant", turn: 0, content: "A whole answer" });
  expect(finished).not.toContain("Stopped");
  expect(await renderRow({ id: "r", role: "assistant", content: "Half", stopped: true, streaming: true })).not.toContain("Stopped");
});

test("a sent message ends with when it was sent, then its copy button at the bottom right", async () => {
  const sent = new Date();
  sent.setHours(6, 45, 0, 0);
  const output = await renderRow({ id: "u1", role: "user", content: "What time is it?", sent: sent.getTime() });
  const text = output.indexOf("What time is it?");
  const time = output.indexOf("<time");
  const copy = output.indexOf('aria-label="Copy message"');
  expect(text).toBeLessThan(time);
  expect(time).toBeLessThan(copy);
  expect(output).toContain(`dateTime="${sent.toISOString()}"`);
  expect(output).toContain(">6:45 AM</time>");
  expect(output).toContain("justify-end");
  expect(output).not.toContain("Play reply aloud");
  // The same row in Hebrew keeps its controls at the right.
  const hebrew = await renderRow({ id: "u2", role: "user", content: "מה השעה?", sent: sent.getTime() });
  expect(hebrew).toContain("justify-end");
  // A message saved before times were kept, or only an image, shows what it has.
  const old = await renderRow({ id: "u3", role: "user", content: "Hi" });
  expect(old).not.toContain("<time");
  expect(old).toContain("Copy message");
  expect(await renderRow({ id: "u4", role: "user", content: "", thumbs: ["data:,"] })).not.toContain("Copy message");
});

test("the thinking and timing lines read in the reply's language, the request's until it has words", async () => {
  const hebrew = await renderRow({
    id: "r", role: "assistant", turn: 0, sent: Date.now(), content: "השעה עכשיו שש וארבעים וחמש בבוקר, יום רביעי.",
    timings: { reply_s: 2.4 }, steps: [{ step_id: 1, action: "thought", label: "Thinking", status: "done", text: "x", seconds: 1.2 }],
  });
  expect(hebrew).toContain("חשב במשך 1.2 שניות");
  expect(hebrew).toContain('lang="he"');
  expect(hebrew).toContain("לקח 2.4 שניות");
  const thinking = await renderRow({ id: "r2", role: "assistant", turn: 1, content: "", streaming: true }, "מה השעה עכשיו?");
  expect(thinking).toContain("חושב…");
  expect(await renderRow({ id: "r3", role: "assistant", turn: 2, content: "", streaming: true }, "What time is it?"))
    .toContain("Thinking…");
});


test("the jump-to-bottom button sits centred under the conversation at every width", async () => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, "document");
  Object.defineProperty(globalThis, "document", { value: { querySelector: () => null }, configurable: true });
  try {
    const { JumpToBottom } = await import("../src/components/ChatView");
    for (const streaming of [false, true]) {
      const html = renderToStaticMarkup(<JumpToBottom streaming={streaming} onJump={() => {}} />);
      expect(html).toContain(streaming ? "Resume scrolling" : "Jump to bottom");
      expect(html).toContain("justify-center");
      // Pushed to the right edge, it floats in open space beside a centred conversation.
      expect(html).not.toMatch(/\b(?:sm|md|lg|xl):justify-(?:end|start)\b/);
      expect(html).not.toMatch(/\b(?:sm|md|lg|xl):p[rl]-/);
    }
  } finally {
    if (previous) Object.defineProperty(globalThis, "document", previous);
    else Reflect.deleteProperty(globalThis, "document");
  }
});

test("only a saved reply with deferred activity offers to fetch its steps", async () => {
  const message: ChatMessage = { id: "r", role: "assistant", request: "key", content: "Finished" };
  expect(await renderRow({ ...message, deferred_steps: true })).toContain("Show earlier steps");
  expect(await renderRow(message)).not.toContain("Show earlier steps");
});

test("a completed reply shows its own clock and measured rate, even without duration", async () => {
  const sent = new Date();
  sent.setHours(21, 20, 0, 0);
  const reply: ChatMessage = { id: "a", role: "assistant", content: "Done.", turn: 1, sent: sent.getTime() };
  const html = await renderRow({ ...reply, timings: { tps: 42.5 } });
  expect(html).toContain(`dateTime="${sent.toISOString()}"`);
  expect(html.indexOf("<time")).toBeGreaterThan(html.indexOf('aria-label="Reply actions"'));
  expect(html).toContain("42.5\u00a0TPS");
  expect(html).not.toContain("Done in");
  const clockOnly = await renderRow(reply);
  expect(clockOnly).toContain("<time");
  expect(clockOnly).not.toContain("TPS");
  expect(await renderRow({ ...reply, streaming: true })).not.toContain("<time");
  expect(await renderRow({ ...reply, sent: undefined })).not.toContain("<time");
});

test("only the answer belongs in the reply's body, with controls outside and no thought expander", async () => {
  const message: ChatMessage = {
    id: "answer", role: "assistant", turn: 0, sent: Date.now(), content: "Dates use UTC.",
    steps: [{ step_id: 1, action: "thought", label: "Thinking", status: "done", text: "Check dates.", seconds: 1.2 }],
  };
  const html = await renderRow(message);
  const bubble = html.indexOf('class="reply-body"');
  expect(bubble).toBeGreaterThan(0);
  expect(html).not.toContain("Check dates.");
  expect(html).not.toContain("step-log");
  expect(html).not.toContain("<details");
  expect(html.indexOf("Thought for 1.2s")).toBeGreaterThan(html.indexOf('aria-label="Reply actions"'));
  const complete = await renderRow({ ...message, sent: Date.now(), timings: {reply_s: 8, tps: 42.5},
    steps: [...message.steps!, {...message.steps![0], step_id: 2, seconds: 2.3}] });
  expect(complete).toMatch(/class="reply-footer [^"]*whitespace-nowrap/);
  expect(complete).toMatch(/class="reply-metrics [^"]*overflow-x-auto/);
  expect(complete).not.toMatch(/class="reply-(?:footer|metrics) [^"]*flex-wrap/);
  expect(complete.indexOf("<time")).toBeGreaterThan(complete.indexOf("Dates use UTC."));
  expect(complete.indexOf("42.5\u00a0TPS")).toBeGreaterThan(complete.indexOf("<time"));
  expect(complete.indexOf("Thought for 3.5s")).toBeGreaterThan(complete.indexOf("42.5\u00a0TPS"));
  expect(await renderRow({...message, streaming: true})).not.toContain("Thought for");
  expect(await renderRow({...message, steps: [{...message.steps![0], seconds: 0}]})).not.toContain("Thought");
  expect(html.indexOf("Dates use UTC.")).toBeGreaterThan(bubble);
  expect(html.indexOf('aria-label="Reply actions"')).toBeGreaterThan(html.indexOf("Dates use UTC."));
  expect(await renderRow({ ...message, streaming: true, content: "" })).not.toContain("reply-body");
});

test("only today's replies show thinking time, with a clock and no Today prefix", async () => {
  const message: ChatMessage = {
    id: "time", role: "assistant", turn: 2, content: "Done.", timings: { reply_s: 8, tps: 42.5 },
    steps: [{ step_id: 1, action: "thought", label: "Thinking", status: "done", seconds: 1.2 }],
  };
  const midnight = new Date().setHours(0, 0, 0, 0);
  const today = await renderRow({ ...message, sent: midnight });
  expect(today).toContain("Thought for 1.2s");
  expect(today).not.toContain("Today");
  expect(today).not.toContain("Yesterday");
  const yesterday = await renderRow({ ...message, sent: midnight - 1 });
  expect(yesterday).toContain("Yesterday");
  expect(yesterday).toContain("42.5\u00a0TPS");
  expect(yesterday).not.toContain("Thought for");
  expect(await renderRow(message)).not.toContain("Thought for");
});
