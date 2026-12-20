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
  refreshing: false,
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

test("instructions do not suppress an empty search result or its clear action", () => {
  const html = renderToStaticMarkup(
    <MemoryView {...memoryProps} query="fixture query" notes={[{ number: 1, text: "Fixture instruction" }]} />,
  );
  expect(html).toContain('aria-labelledby="instructions-heading"');
  expect(html).toContain("“fixture query”");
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

test("a failed initial connection offers another attempt", () => {
  const html = renderToStaticMarkup(
    <GateView mode="maintenance" title="Fixture outage" copy="Fixture failure" isLocal={false}
      statusState="down" statusDetail="" theme="system" onCycleTheme={noop}
      onOpenAccessibility={noop} onAcceptTerms={async () => {}} onRetry={noop} />,
  );
  expect(html).toMatch(/>Try again<\/button>/);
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
  expect(html).toContain("Saved memories");
  expect(html).not.toContain("Forget selected");
  const selected = renderToStaticMarkup(<MemoryView {...memoryProps} items={items} count={1} selectedIds={new Set(["m"])} />);
  expect(selected).toContain("Forget selected");
});
