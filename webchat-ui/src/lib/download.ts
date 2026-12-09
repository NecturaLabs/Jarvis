/** Reading a download whole while saying how far it has got. */
/**
 * Read a response body whole, telling `onProgress` how many bytes have come (and how many will,
 * when the server said), at most every `everyMs`, so a long download shows it is moving.
 */
export async function readWithProgress(
  response: Response,
  onProgress: (received: number, total: number | undefined) => void,
  everyMs = 250,
  now: () => number = () => performance.now(),
): Promise<Blob> {
  const length = Number(response.headers.get("Content-Length"));
  const total = Number.isFinite(length) && length > 0 ? length : undefined;
  const type = response.headers.get("Content-Type") || "";
  if (!response.body) return await response.blob();
  const reader = response.body.getReader();
  const parts: Uint8Array[] = [];
  let received = 0;
  let told = -Infinity;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    parts.push(value);
    received += value.byteLength;
    if (now() - told >= everyMs) {
      told = now();
      onProgress(received, total);
    }
  }
  onProgress(received, total);
  return new Blob(parts as BlobPart[], { type });
}

/** "2.1 of 11 MB", or "2.1 MB" when the size is not known. */
export function downloadedWords(received: number, total: number | undefined): string {
  const mb = (bytes: number) => (bytes / 1_000_000).toLocaleString("en", { maximumFractionDigits: 1 });
  return total ? `${mb(received)} of ${mb(total)} MB` : `${mb(received)} MB`;
}
