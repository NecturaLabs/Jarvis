import { afterEach, describe, expect, test } from "bun:test";

// api.ts reads the API address from the page's meta tag when it loads
Object.defineProperty(globalThis, "document", { value: { querySelector: () => null }, configurable: true });
const { apiFetch, NotFoundError } = await import("../src/lib/api");
Reflect.deleteProperty(globalThis, "document");

const realFetch = globalThis.fetch;

afterEach(() => {
  globalThis.fetch = realFetch;
});

function answering(status: number, body: unknown): void {
  globalThis.fetch = (async () => new Response(JSON.stringify(body), { status })) as unknown as typeof fetch;
}

describe("a chat link the server does not know", () => {
  test("is told apart from other failures, so the page can just go home", async () => {
    answering(404, { error: "This chat could not be found." });
    await expect(apiFetch("/api/chat?chat=gone", undefined, async () => {})).rejects.toBeInstanceOf(NotFoundError);
  });

  test("other failures stay plain errors", async () => {
    answering(500, { error: "Broken." });
    const result = apiFetch("/api/chat?chat=x", undefined, async () => {});
    await expect(result).rejects.toThrow("Broken.");
    await expect(result).rejects.not.toBeInstanceOf(NotFoundError);
  });
});
