import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { VoiceLine, type Voice } from "../src/components/VoiceLine";

const html = (voice: Voice) => renderToStaticMarkup(<VoiceLine voice={voice} phrases={["Hey Jarvis", "Yo Jarvis"]} onCancel={() => {}} />);

test("an idle microphone says nothing, in an element a screen reader already watches", () => {
  expect(html({ kind: "off" })).toBe('<div class=""><span role="status" class="min-w-0 flex-1"></span></div>');
});

test("it says what to say", () => {
  expect(html({ kind: "listening" })).toContain(
    'Say <span translate="no">“Hey Jarvis”</span> or <span translate="no">“Yo Jarvis”</span>, then your request.',
  );
});

test("a request being said shows its words and can be cancelled", () => {
  const line = html({ kind: "hearing", words: "play some jazz" });
  expect(line).toContain("play some jazz");
  expect(line).toContain("Cancel");
});

test("the time of a dictation is shown and not read out every second", () => {
  const line = html({ kind: "dictating", seconds: 72 });
  expect(line).toMatch(/aria-hidden="true"[^>]*>1:12</);
  expect(line.match(/role="status"[^>]*>([^<]*)</)?.[1]).not.toContain("1:12");
});
