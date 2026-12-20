import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { FilesView } from "../src/components/FilesView";

function preview(path: string) {
  const noop = () => undefined;
  const selectedFile = { path, name: path, content: "# Example", revision: "v1", size: 9, truncated: false, binary: false };
  return renderToStaticMarkup(
    <FilesView onArtifacts={noop} layout={{ order: "name", grid: false }} onLayoutChange={noop} dirData={null} currentPath="" loadingDir={false} selectedFile={selectedFile}
      openingFilePath="" loadingFile={false} fileError="" errorText="" canRename canEdit
      onLoadDir={noop} onOpenFile={noop} onClearMobileFile={noop} mobileDetailOpen
      onDownload={noop} onRequestRename={noop} onUploadDocument={async () => {}}
      onSaveFile={async () => {}} onAskJarvis={noop} onOpenLightbox={noop} onExpandVisual={noop} />,
  );
}

test("opening Markdown renders the document and source files keep their wrapping control", () => {
  expect(preview("notes.md")).toMatch(/<h[1-6][^>]*>Example<\/h/);
  expect(preview("program.py")).toContain(">Wrap<");
});

test("a document with a text-like header never becomes editable as plain text", () => {
  for (const path of ["notes.PDF", "notes.docx", "notes.xlsx"]) {
    const html = preview(path);
    expect(html).toContain("Download this document");
    expect(html).not.toContain(">Edit<");
    expect(html).not.toContain("# Example");
  }
});
