import { document_type } from "@contracts/choices.json";
import { document as limits } from "@contracts/limits.json";

const VISIBLE_DOCUMENT = new RegExp(`^[^.][^/\\\\]*\\.(${document_type.join("|")})$`, "i");

/** Build a create-only request for the current workspace folder. */
export async function documentUpload(file: File, folder: string) {
  if (!VISIBLE_DOCUMENT.test(file.name) || /[/\\\x00-\x1f]/.test(file.name)) {
    throw new Error("Choose a PDF, Word (.docx) or Excel (.xlsx) file with a visible filename.");
  }
  if (!file.size || file.size > limits.bytes) {
    throw new Error("Choose a non-empty document up to 16 MB.");
  }
  const bytes = new Uint8Array(await file.arrayBuffer());
  const chunks: string[] = [];
  // A multiple of three keeps base64 padding confined to the last chunk.
  const stride = 3 * 8192;
  for (let i = 0; i < bytes.length; i += stride) {
    chunks.push(btoa(String.fromCharCode(...bytes.subarray(i, i + stride))));
  }
  return {
    version: 2,
    path: folder ? folder + "/" + file.name : file.name,
    encoding: "base64",
    content: chunks.join(""),
  };
}
