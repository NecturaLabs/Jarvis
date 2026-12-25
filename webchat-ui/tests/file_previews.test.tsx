import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { FilesView } from "../src/components/FilesView";

function preview(path: string, truncated = false) {
  const noop = () => undefined;
  const selectedFile = { path, name: path, content: "# Example", revision: "v1", size: 5_000_000, truncated, binary: false };
  return renderToStaticMarkup(
    <FilesView onArtifacts={noop} layout={{ order: "name", grid: false }} onLayoutChange={noop} dirData={null} currentPath="" loadingDir={false} selectedFile={selectedFile}
      openingFilePath="" loadingFile={false} fileError="" errorText="" canRename canEdit
      onLoadDir={noop} onOpenFile={noop} onClearMobileFile={noop} mobileDetailOpen
      onDownload={noop} onRequestRename={noop} uploads={[]} onUpload={noop} onRemoveUpload={noop} onRetryUpload={noop}
      onSaveFile={async () => {}} onAskJarvis={noop} onOpenLightbox={noop} onExpandVisual={noop} />,
  );
}

test("opening Markdown renders the document and source files keep their wrapping control", () => {
  expect(preview("notes.md")).toMatch(/<h[1-6][^>]*>Example<\/h/);
  expect(preview("program.py")).toContain(">Wrap<");
});

test("a long file says that only its start is shown, without naming a size for it", () => {
  const html = preview("long.txt", true);
  expect(html).toContain("5.0\u00a0MB · showing only the start<");
  expect(preview("long.txt")).not.toContain("showing only");
});

test("a document with a text-like header never becomes editable as plain text", () => {
  for (const path of ["notes.PDF", "notes.docx", "notes.xlsx"]) {
    const html = preview(path);
    expect(html).toContain("Download this document");
    expect(html).not.toContain(">Edit<");
    expect(html).not.toContain("# Example");
  }
});

test("folder rows show the count and combined contents, not the directory inode size", () => {
  const noop = () => undefined;
  const entries = [
    { path: "notes", name: "notes", kind: "dir" as const, size: 4096, totals: { files: 1, bytes: 512 } },
    { path: "images", name: "images", kind: "dir" as const, size: 4096, totals: { files: 2, bytes: 8192 } },
  ];
  const html = renderToStaticMarkup(
    <FilesView onArtifacts={noop} layout={{ order: "name", grid: true }} onLayoutChange={noop}
      dirData={{ path: "", entries }} currentPath="" loadingDir={false} selectedFile={null}
      openingFilePath="" loadingFile={false} fileError="" errorText="" canRename canEdit
      onLoadDir={noop} onOpenFile={noop} onClearMobileFile={noop} mobileDetailOpen={false}
      onDownload={noop} onRequestRename={noop} uploads={[]} onUpload={noop} onRemoveUpload={noop} onRetryUpload={noop}
      onSaveFile={async () => {}} onAskJarvis={noop} onOpenLightbox={noop} onExpandVisual={noop} />,
  );
  expect(html).toContain("0 files");
  expect(html).toContain("1 file<");
  expect(html).toContain("2 files");
  expect(html).toContain("512\u00a0B");
  expect(html).toContain("8.2\u00a0KB");
  expect(html).not.toContain("4.0\u00a0KB");
});
