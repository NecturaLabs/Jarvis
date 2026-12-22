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

test("a failed initial connection offers another attempt", () => {
  const html = renderToStaticMarkup(
    <GateView mode="maintenance" title="Fixture outage" copy="Fixture failure" isLocal={false}
      statusState="down" statusDetail=""
      onOpenAppearance={noop} onAcceptTerms={async () => {}} onRetry={noop} />,
  );
  expect(html).toMatch(/>Try again<\/button>/);
  expect(html).toContain("Fixture outage");
  expect(html).toContain("Fixture failure");
  expect(html).not.toContain("connection");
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

test("the sign-in page speaks of the service only when it is down or busy", () => {
  const page = (statusState: "up" | "partial" | "down") => renderToStaticMarkup(
    <GateView mode="signin" title="Sign in to Jarvis" copy="" isLocal={false} loginProviders={{ discord: true, google: true }}
      statusState={statusState} statusDetail="Fixture detail" onOpenAppearance={noop} onAcceptTerms={async () => {}} onRetry={noop} />,
  );
  expect(page("up")).not.toContain("Fixture detail");
  for (const state of ["partial", "down"] as const) expect(page(state)).toContain("Fixture detail");
  expect(page("up")).toContain("Continue with Discord");
  expect(page("up")).toContain("Terms of use");
});
