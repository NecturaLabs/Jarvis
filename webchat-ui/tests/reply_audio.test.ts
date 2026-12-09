import { expect, test } from "bun:test";
import { loadReplyAudio } from "../src/lib/replyAudio";
import { ServiceUnavailableError } from "../src/lib/connection";

const ok = () => Promise.resolve(new Response(new Blob(["RIFF"], { type: "audio/wav" })));
// What Safari's fetch gives when the connection drops while the body downloads.
const dropped = () => Promise.resolve({ blob: () => Promise.reject(new TypeError("Load failed")) } as unknown as Response);

test("a reply's audio whose download dropped is fetched once more, unseen", async () => {
  const tries = [dropped, ok];
  const blob = await loadReplyAudio(() => tries.shift()!());
  expect(await blob.text()).toBe("RIFF");
  expect(tries).toHaveLength(0);
});

test("a connection that stays down is reported plainly, never in the browser's words", async () => {
  const err = await loadReplyAudio(dropped).catch((e: unknown) => e);
  expect(err).toBeInstanceOf(ServiceUnavailableError);
  expect((err as Error).message).not.toContain("Load failed");
});

test("an error the server gave is not retried", async () => {
  let calls = 0;
  const err = await loadReplyAudio(() => { calls++; return Promise.reject(new Error("No reply to play.")); }).catch((e: unknown) => e);
  expect((err as Error).message).toBe("No reply to play.");
  expect(calls).toBe(1);
});
