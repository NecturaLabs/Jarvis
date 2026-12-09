import { describe, expect, test } from "bun:test";
import { downloadedWords, readWithProgress } from "../src/lib/download";

describe("a download", () => {
  test("is read whole and says how far it has got as it comes", async () => {
    const pieces = [new Uint8Array(400_000), new Uint8Array(600_000), new Uint8Array(1_000_000)];
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        for (const piece of pieces) controller.enqueue(piece);
        controller.close();
      },
    });
    const response = new Response(body, {
      headers: { "Content-Length": "2000000", "Content-Type": "application/zip" },
    });
    const told: [number, number | undefined][] = [];
    let clock = 0;
    const blob = await readWithProgress(response, (got, total) => told.push([got, total]), 250, () => (clock += 300));
    expect(blob.size).toBe(2_000_000);
    expect(blob.type).toBe("application/zip");
    expect(told.at(-1)).toEqual([2_000_000, 2_000_000]);
    expect(told[0]).toEqual([400_000, 2_000_000]);
  });

  test("names its progress in megabytes, with the size when known", () => {
    expect(downloadedWords(2_100_000, 11_000_000)).toBe("2.1 of 11 MB");
    expect(downloadedWords(2_100_000, undefined)).toBe("2.1 MB");
  });
});
