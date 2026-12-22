import { describe, expect, test } from "bun:test";
import { failureText, loadInitialProfile, MAINTENANCE, OFFLINE, runFailure, ServiceUnavailableError, unreachableWords } from "../src/lib/connection";

describe("initial chat connection", () => {
  test("a rejected fetch reports maintenance without the browser's error text", async () => {
    const request = async () => {
      throw new TypeError("NetworkError when attempting to fetch resource.");
    };
    const result = loadInitialProfile(request);
    await expect(result).rejects.toBeInstanceOf(ServiceUnavailableError);
    await expect(result).rejects.not.toThrow("NetworkError");
  });

  test("a server that never answers reports maintenance, and the question is given up", async () => {
    let given: AbortSignal | undefined;
    const request = (signal: AbortSignal) => new Promise<Response>((_resolve, reject) => {
      given = signal;
      signal.addEventListener("abort", () => reject(signal.reason));
    });
    await expect(loadInitialProfile(request, 5)).rejects.toBeInstanceOf(ServiceUnavailableError);
    expect(given?.aborted).toBe(true);
  });

  test("an answer that came in time may take longer to read", async () => {
    let given: AbortSignal | undefined;
    const slow = { status: 200, ok: true, json: async () => { await Bun.sleep(20); return { name: null }; } } as Response;
    const result = loadInitialProfile(async (signal) => { given = signal; return slow; }, 5);
    await expect(result).resolves.toEqual({ name: null } as never);
    expect(given?.aborted).toBe(false);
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

describe("an action that could not reach the server says what happened and what to do", () => {
  const offline = "No connection. Your message is still in the box.";
  // `call` turns a fetch that rejects into this: the browser's own TypeError is its cause.
  const unreachable = () => new ServiceUnavailableError(MAINTENANCE, { cause: new TypeError("Load failed") });

  test("a request the browser could not send reads as the action's own words, not maintenance", () => {
    expect(failureText(unreachable(), "x", offline)).toBe(offline);
    expect(failureText(new TypeError("Load failed"), "x", offline)).toBe(offline);
  });

  test("a gateway that answered 5xx is the server really being down: maintenance", () => {
    expect(failureText(new ServiceUnavailableError(MAINTENANCE), "x", offline)).toBe(MAINTENANCE);
  });

  test("the server's own error text and the fallback are unchanged", () => {
    expect(failureText(new Error("This chat could not be found."), "x", offline)).toBe("This chat could not be found.");
    expect(failureText("odd", "Could not send message.", offline)).toBe("Could not send message.");
  });

  test("without action words an unreachable backend still reads as maintenance", () => {
    expect(failureText(unreachable(), "x")).toBe(MAINTENANCE);
  });
});

test("a device with no network is told so, and a server that answered is not called offline", () => {
  const was = Object.getOwnPropertyDescriptor(globalThis, "navigator");
  Object.defineProperty(globalThis, "navigator", { value: { onLine: false }, configurable: true });
  try {
    expect(failureText(new TypeError("Load failed"), "x")).toBe(OFFLINE);
    expect(failureText(new TypeError("Load failed"), "x", "Not sent.")).toBe("Not sent.");
    expect(failureText(new ServiceUnavailableError(MAINTENANCE), "x")).toBe(MAINTENANCE);
  } finally {
    if (was) Object.defineProperty(globalThis, "navigator", was);
    else Reflect.deleteProperty(globalThis, "navigator");
  }
});

test("only a device without a network is told so: otherwise the service is under maintenance", () => {
  const kept = "Your message is still in the box.";
  const failed = () => failureText(new TypeError("Load failed"), "x");
  expect(unreachableWords(kept)).toBe("Jarvis is under maintenance. " + kept);
  expect(failed()).toBe(MAINTENANCE);
  Object.defineProperty(globalThis.navigator, "onLine", { value: false, configurable: true });
  try {
    expect(unreachableWords(kept)).toBe("You’re offline. " + kept);
    expect(failed()).toBe(OFFLINE);
  } finally {
    Reflect.deleteProperty(globalThis.navigator, "onLine");
  }
});

describe("a run that failed", () => {
  test("shows the reference its log lines are found by, when it has one", () => {
    expect(runFailure({ error: "Try again.", reference: "0f3c5a7e" })).toBe("Try again. (Reference 0f3c5a7e)");
    expect(runFailure({ error: "Try again." })).toBe("Try again.");
    expect(runFailure({ reference: "0f3c5a7e" })).toBe("Jarvis couldn’t finish that reply. (Reference 0f3c5a7e)");
  });
});
