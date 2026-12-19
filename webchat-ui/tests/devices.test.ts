import { describe, expect, test } from "bun:test";
import { codeFromLink, describeDevice, normalizeCode, seenWords } from "../src/lib/devices";

describe("the code a tester types on the /device page", () => {
  test("reads any case, spaces and dashes", () => {
    expect(normalizeCode("kxrt bpqm")).toBe("KXRT-BPQM");
    expect(normalizeCode("KXRT-BPQM")).toBe("KXRT-BPQM");
  });

  test("is nothing until it is eight letters of the alphabet", () => {
    expect(normalizeCode("KXRT-BPQ")).toBe("");
    expect(normalizeCode("KXRT-BPQA")).toBe("");
    expect(normalizeCode("")).toBe("");
  });

  test("comes from the link jarvis login printed", () => {
    expect(codeFromLink("?code=KXRT-BPQM")).toBe("KXRT-BPQM");
    expect(codeFromLink("?other=1")).toBe("");
  });
});

describe("the Devices list", () => {
  test("says when a computer was last seen", () => {
    expect(seenWords(1000, 1010)).toBe("just now");
    expect(seenWords(0, 600)).toBe("10 min ago");
    expect(seenWords(0, 7200)).toBe("2 h ago");
    expect(seenWords(0, 86400)).toBe("yesterday");
    expect(seenWords(0, 86400 * 3)).toBe("3 days ago");
  });

  test("names a computer by what it said about itself", () => {
    expect(describeDevice({ name: "laptop", system: "macOS", version: "0.1.0" })).toBe("laptop, macOS, Jarvis 0.1.0");
    expect(describeDevice({ name: "", system: "", version: "" })).toBe("A computer");
  });
});
