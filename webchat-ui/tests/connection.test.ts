import { describe, expect, test } from "bun:test";
import { failureText, loadInitialProfile, MAINTENANCE, ServiceUnavailableError } from "../src/lib/connection";

describe("initial chat connection", () => {
  test("a rejected fetch reports maintenance without the browser's error text", async () => {
    const request = async () => {
      throw new TypeError("NetworkError when attempting to fetch resource.");
    };
    const result = loadInitialProfile(request);
    await expect(result).rejects.toBeInstanceOf(ServiceUnavailableError);
    await expect(result).rejects.not.toThrow("NetworkError");
  });

  for (const status of [502, 503, 504, 521, 522, 523, 524, 530]) {
    test(`HTTP ${status} reports maintenance without parsing the proxy body`, async () => {
      const response = new Response("Untrusted proxy body", { status });
      await expect(loadInitialProfile(async () => response)).rejects.toBeInstanceOf(ServiceUnavailableError);
      expect(response.bodyUsed).toBe(false);
    });
  }

  for (const status of [401, 403, 500]) {
    test(`HTTP ${status} is not maintenance`, async () => {
      const response = new Response(null, { status });
      const result = loadInitialProfile(async () => response);
      await expect(result).rejects.toBeInstanceOf(Error);
      await expect(result).rejects.not.toBeInstanceOf(ServiceUnavailableError);
    });
  }

  test("unexpected request and decoding errors are not maintenance", async () => {
    const unexpected = new Error("Unexpected failure");
    const request = async () => {
      throw unexpected;
    };
    await expect(loadInitialProfile(request)).rejects.toBe(unexpected);
    const invalid = new Response("not JSON");
    await expect(loadInitialProfile(async () => invalid)).rejects.toBeInstanceOf(SyntaxError);
  });

  test("retry can return the initial signed-out profile normally", async () => {
    const profile = { name: null, login: { discord: true } };
    let attempts = 0;
    const request = async () =>
      ++attempts === 1 ? new Response(null, { status: 503 }) : Response.json(profile);
    await expect(loadInitialProfile(request)).rejects.toBeInstanceOf(ServiceUnavailableError);
    await expect(loadInitialProfile(request)).resolves.toEqual(profile);
  });
});

test("an unreachable backend reads as maintenance, never as the browser's words", () => {
  expect(failureText(new TypeError("Load failed"), "Could not send message.")).toBe(MAINTENANCE);
  expect(failureText(new ServiceUnavailableError(MAINTENANCE), "x")).toBe(MAINTENANCE);
  expect(failureText(new Error("This chat could not be found."), "x")).toBe("This chat could not be found.");
  expect(failureText("odd", "Could not send message.")).toBe("Could not send message.");
});
