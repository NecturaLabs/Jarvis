import { afterEach, expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { attachment } from "@contracts/texts.json";
import { PendingFiles, SentFiles, uploadState } from "../src/components/Attachments";
import { SessionEndedError } from "../src/lib/api";
import {
  answer, dropped, isPicture, pendingFile, plainWords, RefusedFileError, splitFiles, tooLarge, upload, withFiles,
} from "../src/lib/attachments";
import { ServiceUnavailableError } from "../src/lib/connection";
import { ChatDrafts } from "../src/lib/workspaceState";

const file = (name: string, text = "x", type = "") => new File([text], name, { type });

test("a sent message names each file on a line of its own, as the server writes it", () => {
  const line = attachment.line.replace("{path}", "attachments/notes.txt");
  expect(withFiles("Read this", [{ name: "notes.txt" }])).toBe(`Read this\n\n${line}`);
  expect(withFiles("", [{ name: "notes.txt" }])).toBe(line);
  expect(withFiles("No files", [])).toBe("No files");
  expect(withFiles("", [{ name: "$& cost.txt" }])).toContain("attachments/$& cost.txt");
});

test("the files of a message are told from its words, also between the words of two messages", () => {
  const text = withFiles("Read these", [{ name: "a [1].txt" }, { name: "b.zip" }]);
  expect(splitFiles(text)).toEqual({ words: "Read these", paths: ["attachments/a [1].txt", "attachments/b.zip"] });
  expect(splitFiles(`${text}\n\nAnd be quick`).words).toBe("Read these\n\nAnd be quick");
  expect(plainWords(text)).toBe("Read these · a [1].txt, b.zip");
  expect(plainWords(withFiles("", [{ name: "b.zip" }]))).toBe("b.zip");
});

test("words that only look like it stay words", () => {
  for (const text of ["a\n\n\n\nb", "[Attached file: ]", "[Attached file: notes.txt]", "See [Attached file: attachments/a.txt] there"]) {
    expect(splitFiles(text)).toEqual({ words: text, paths: [] });
  }
});

test("a picture is one for the model only in a kind, a size and a number that it takes", () => {
  expect(isPicture(file("a.png", "x", "image/png"), 0)).toBe(true);
  expect(isPicture(file("a.png", "x", "image/png"), 4)).toBe(false);
  expect(isPicture(file("a.svg", "x", "image/svg+xml"), 0)).toBe(false);
  expect(isPicture(file("a.png", "", "image/png"), 0)).toBe(false);
  expect(tooLarge({ size: 50 * 1024 * 1024 } as File)).toBe("");
  expect(tooLarge({ size: 50 * 1024 * 1024 + 1 } as File)).toBe(attachment.large);
});

test("a dropped folder is told apart from the files beside it", () => {
  const item = (name: string, isDirectory: boolean) => ({
    kind: "file", getAsFile: () => file(name), webkitGetAsEntry: () => ({ isDirectory }),
  });
  const got = dropped({ items: [item("a.txt", false), item("docs", true), { kind: "string" }], files: [] } as unknown as DataTransfer);
  expect(got.files.map(({ name }) => name)).toEqual(["a.txt"]);
  expect(got.hasFolder).toBe(true);
});

test("what the server says to a file is kept, refused for good, or worth another try", () => {
  expect(answer(200, '{"file":"ab","name":"a.txt"}')).toEqual({ file: "ab", name: "a.txt" });
  const said = (status: number, body: string) => {
    try { answer(status, body); } catch (error) { return error as Error; }
    throw new Error("it was kept");
  };
  expect(said(415, '{"error":"It is a program."}')).toBeInstanceOf(RefusedFileError);
  expect(said(415, '{"error":"It is a program."}').message).toBe("It is a program.");
  expect(said(429, '{"error":"Wait."}')).not.toBeInstanceOf(RefusedFileError);
  expect(said(503, '{"error":"Not checked."}').message).toBe("Not checked.");
  expect(said(502, "<html>")).toBeInstanceOf(ServiceUnavailableError);
  expect(said(401, "{}")).toBeInstanceOf(SessionEndedError);
  expect(said(403, '{"terms":true}')).toBeInstanceOf(SessionEndedError);
});

/** Stands in for the browser's own, and answers when told to. */
class FakeRequest {
  static made: FakeRequest[] = [];
  upload: { onprogress?: (event: { loaded: number }) => void } = {};
  onload?: () => void;
  onabort?: () => void;
  onloadend?: () => void;
  status = 200;
  responseText = "{}";
  path = "";
  open(_method: string, path: string) { this.path = path; }
  setRequestHeader() {}
  send() { FakeRequest.made.push(this); }
  abort() { this.onabort?.(); this.onloadend?.(); }
  end() { this.onload?.(); this.onloadend?.(); }
}
const real = globalThis.XMLHttpRequest;
afterEach(() => { globalThis.XMLHttpRequest = real; FakeRequest.made = []; });
const settled = () => new Promise((resolve) => setTimeout(resolve, 0));

test("files go one after another, and a cancelled one makes room for the next", async () => {
  globalThis.XMLHttpRequest = FakeRequest as unknown as typeof XMLHttpRequest;
  const stop = new AbortController(), seen: number[] = [];
  const open = new AbortController().signal;
  const first = upload("/one", file("a", "1234"), { signal: stop.signal, onProgress: (sent) => seen.push(sent) });
  const second = upload("/two", file("b"), { signal: open, onProgress: () => {} });
  const ends = first.catch((error: Error) => error.name);
  await settled();
  expect(FakeRequest.made.map(({ path }) => path)).toEqual(["/one"]);
  FakeRequest.made[0]!.upload.onprogress?.({ loaded: 2 });
  FakeRequest.made[0]!.upload.onprogress?.({ loaded: 9 });
  expect(seen).toEqual([0.5, 1]);
  stop.abort();
  expect(await ends).toBe("AbortError");
  await settled();
  expect(FakeRequest.made.map(({ path }) => path)).toEqual(["/one", "/two"]);
  FakeRequest.made[1]!.responseText = '{"file":"cd"}';
  FakeRequest.made[1]!.end();
  expect(await second).toEqual({ file: "cd" });
});

test("a file cancelled before its turn is never sent", async () => {
  globalThis.XMLHttpRequest = FakeRequest as unknown as typeof XMLHttpRequest;
  const stop = new AbortController();
  stop.abort();
  await expect(upload("/one", file("a"), { signal: stop.signal, onProgress: () => {} })).rejects.toThrow();
  expect(FakeRequest.made).toHaveLength(0);
});

test("a file stays with its words while it uploads, also when its chat gets another name", () => {
  const drafts = new ChatDrafts();
  const one = pendingFile(file("a.txt")), draft = drafts.open();
  draft.files = [one];
  drafts.adopt("started");
  drafts.open().text = "meanwhile";
  drafts.release("started");
  drafts.change(one.localId, { id: "ab" });
  expect(drafts.open().files[0]).toMatchObject({ name: "a.txt", id: "ab" });
  expect(one.stop.signal.aborted).toBe(false);
  drafts.clear();
  expect(one.stop.signal.aborted).toBe(true);
});

test("each file says how far it has got", () => {
  const state = { size: 2_000_000, sent: 0 };
  expect(uploadState(state)).toStartWith("Waiting");
  expect(uploadState({ ...state, sent: 0.426 })).toStartWith("42% of");
  expect(uploadState({ ...state, sent: 1 })).toBe("Checking…");
  expect(uploadState({ ...state, sent: 1, id: "a" })).not.toContain("%");
  expect(uploadState({ ...state, error: "No." })).toBe("No.");
});

test("only a file that may still be taken offers another try", () => {
  const one = { ...pendingFile(file("a.exe")), error: "It is a program." };
  const draw = (refused: boolean) => renderToStaticMarkup(
    <PendingFiles files={[{ ...one, refused }]} label="Files" onRemove={() => {}} onRetry={() => {}} />);
  expect(draw(true)).not.toContain("Try again");
  expect(draw(false)).toContain("Try again");
  expect(draw(true)).toContain('role="alert"');
});

test("a sent file opens in Files where the account has them", () => {
  const paths = ["attachments/plan.pdf"];
  expect(renderToStaticMarkup(<SentFiles paths={paths} onOpen={() => {}} />)).toContain("Open plan.pdf in Files");
  expect(renderToStaticMarkup(<SentFiles paths={paths} />)).not.toContain("<button");
  expect(renderToStaticMarkup(<SentFiles paths={[]} />)).toBe("");
});
