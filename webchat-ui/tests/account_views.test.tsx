import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { GateView } from "../src/components/GateView";
import { MemoryView } from "../src/components/MemoryView";
import { VoiceCatalogueView } from "../src/components/VoiceCatalogueView";

const noop = () => {};
const memoryProps = {
  items: [],
  notes: [],
  count: 0,
  more: false,
  query: "",
  loading: false,
  loaded: true,
  searching: false,
  errorText: "",
  selectedIds: new Set<string>(),
  onSearchChange: noop,
  onSearchImmediate: noop,
  onReload: noop,
  onLoadMore: noop,
  onToggleSelect: noop,
  onToggleSelectAll: noop,
  onRequestForget: noop,
  onRequestForgetNote: noop,
};

test("a failed initial Memory read has an alert and no empty result", () => {
  const html = renderToStaticMarkup(<MemoryView {...memoryProps} errorText="Fixture failed" />);
  expect(html).toContain('role="alert"');
  expect(html).not.toContain("Nothing kept yet");
});

test("a search covers the instructions too, and says so when nothing matches", () => {
  const search = (query: string) => renderToStaticMarkup(
    <MemoryView {...memoryProps} query={query} notes={[{ number: 1, text: "Fixture instruction" }]} />,
  );
  const found = search("INSTRUCTION");
  expect(found).toContain("Fixture instruction");
  expect(found).not.toContain("Nothing about");
  const html = search("fixture query");
  expect(html).not.toContain("Fixture instruction");
  expect(html).toContain("Nothing about “<bdi>fixture query</bdi>”.");
  expect(html).toMatch(/>Clear search<\/button>/);
});

test("a failed profile read in Voices does not present a default selection", () => {
  const html = renderToStaticMarkup(
    <VoiceCatalogueView data={null} loading={false} profileError="Fixture failed"
      previewVoiceId={null} previewLoadingVoiceId={null} onTogglePreview={noop}
      onSaveVoices={async () => {}} onRetry={noop} />,
  );
  expect(html).toContain('role="alert"');
  expect(html).not.toContain('aria-label="Active voice slots"');
});

test("the Speech page owns the spoken reply preference even if the catalogue fails", () => {
  const html = renderToStaticMarkup(
    <VoiceCatalogueView data={null} loading={false} profileError="Offline" speakReplies
      onToggleSpeak={noop} previewVoiceId={null} previewLoadingVoiceId={null} onTogglePreview={noop}
      onSaveVoices={async () => {}} onRetry={noop} />,
  );
  expect(html).toContain('aria-label="Speech"');
  expect(html).toContain("Speak replies");
  expect(html).toContain('aria-checked="true"');
});

test("memory management offers bulk removal only after a selection", () => {
  const items = [{id:"m", text:"A short note", saved:"2026-12-01", changed:"2026-12-01",
    stamp:"2026-12-01", topics:[], recalled:0, outside:false}];
  const html = renderToStaticMarkup(<MemoryView {...memoryProps} items={items} count={1} />);
  expect(html).toContain("A short note");
  expect(html).toMatch(/>Select<\/button>/);
  expect(html).not.toContain('role="checkbox"');
  const selected = renderToStaticMarkup(<MemoryView {...memoryProps} items={items} count={1} selectedIds={new Set(["m"])} />);
  expect(selected).toMatch(/>Forget 1<\/button>/);
  expect(selected).toMatch(/>Done<\/button>/);
});

test("the sign-in page offers both ways to sign in and the terms, and nothing else", () => {
  const html = renderToStaticMarkup(
    <GateView mode="signin" title="Sign in to Jarvis" isLocal={false} loginProviders={{ discord: true, google: true }}
      onOpenAppearance={noop} onAcceptTerms={async () => {}} onOtherAccount={noop} onFocusHeld={noop} />,
  );
  const main = html.slice(html.indexOf("<main"));
  expect(main).not.toMatch(/<p\b/);
  expect(main.match(/href="[^"]*"/g)).toEqual(['href="/auth/start"', 'href="/auth/google/start"', 'href="/terms"']);
});

test("the maintenance page has no control at all, and the no-access page a single one", () => {
  const controls = (mode: "maintenance" | "denied") => {
    const html = renderToStaticMarkup(
      <GateView mode={mode} title="Fixture title" isLocal={false} loginProviders={{ discord: true, google: true }}
        onOpenAppearance={noop} onAcceptTerms={async () => {}} onOtherAccount={noop} onFocusHeld={noop} />,
    );
    return html.slice(html.indexOf("<main")).match(/<(button|a)\b.*?<\/\1>/g)?.map((el) => el.replace(/<[^>]+>/g, "")) ?? [];
  };
  expect(controls("maintenance")).toEqual([]);
  expect(controls("denied")).toEqual(["Use another account"]);
});
