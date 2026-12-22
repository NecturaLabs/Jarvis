import { device_code_letter as ALPHABET } from "@contracts/choices.json";
import { device_code } from "@contracts/limits.json";

/** Signed-in browsers, and computers signed in with `jarvis login` (ADR 0061): what the Devices list and the /device page show. */

export type Device = {
  id: string;
  kind: "browser" | "computer";
  name: string;
  system: string;
  version: string;
  seen: number;
  /** The browser showing the list. */
  current: boolean;
};

export type WaitingDevice = { name: string; system: string; version: string; expires: number };

// RFC 8628's alphabet: consonants only, so no code spells a word and no letter looks like a digit.

/** The code as the server reads it, KXRT-BPQM, from whatever was typed; "" until it is eight letters. */
export function normalizeCode(typed: string): string {
  const letters = typed.toUpperCase().replace(/[^A-Z]/g, "");
  if (letters.length !== device_code.letters || [...letters].some((ch) => !ALPHABET.includes(ch))) return "";
  return `${letters.slice(0, 4)}-${letters.slice(4)}`;
}

/** The code from the link `jarvis login` printed, or "". */
export function codeFromLink(search: string): string {
  return normalizeCode(new URLSearchParams(search).get("code") ?? "");
}

/** When a device was last seen, in words: "just now", "5 min ago", "3 h ago", "2 days ago". */
export function seenWords(seen: number, nowSeconds: number): string {
  const ago = Math.max(0, nowSeconds - seen);
  if (ago < 120) return "just now";
  if (ago < 3600) return `${Math.floor(ago / 60)} min ago`;
  if (ago < 86400) return `${Math.floor(ago / 3600)} h ago`;
  const days = Math.floor(ago / 86400);
  return days === 1 ? "yesterday" : `${days} days ago`;
}

/** What the Devices list calls it: "Firefox on Linux" for a browser, its own name for a computer. */
export function deviceName(device: Pick<Device, "kind" | "name" | "system">): string {
  if (device.kind === "computer") return device.name || "A computer";
  const name = device.name || "Browser";
  return device.system ? `${name} on ${device.system}` : name;
}

/** "Jarvis 0.1.0 on Linux" for a computer, "" for what it did not say and for a browser. */
export function deviceClient(device: Pick<Device, "kind" | "system" | "version">): string {
  if (device.kind !== "computer") return "";
  if (!device.version) return device.system;
  return `Jarvis ${device.version}${device.system ? ` on ${device.system}` : ""}`;
}

/** "laptop, Linux, Jarvis 0.1.0", leaving out what the computer did not say. */
export function describeDevice(device: { name: string; system: string; version: string }): string {
  const parts = [device.name || "A computer"];
  if (device.system) parts.push(device.system);
  if (device.version) parts.push(`Jarvis ${device.version}`);
  return parts.join(", ");
}

const DEVICE_KEY = "jarvis-device-code";

/**
 * The code to show when the page was opened at /device, kept through sign-in and the terms (which
 * come back to "/"); null when no computer is waiting.
 */
export function pendingDeviceCode(): string | null {
  try {
    if (window.location.pathname === "/device") {
      const code = codeFromLink(window.location.search);
      sessionStorage.setItem(DEVICE_KEY, code);
      return code;
    }
    return sessionStorage.getItem(DEVICE_KEY);
  } catch {
    return window.location.pathname === "/device" ? codeFromLink(window.location.search) : null;
  }
}

/** Forget the waiting code and leave the /device address once the tester is done. */
export function forgetDeviceCode(): void {
  try {
    sessionStorage.removeItem(DEVICE_KEY);
  } catch {
    // storage is off: nothing was kept
  }
  if (window.location.pathname === "/device") window.history.replaceState(null, "", "/");
}
