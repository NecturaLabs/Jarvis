import type { AccessibilityPrefs, BusySendMode, ResponseMode, TextSizeMode, ThemeMode } from "@/types";

export const DEFAULT_PREFS: AccessibilityPrefs = {
  theme: "system",
  textSize: "default",
  responseMode: "streamed",
  busySendMode: "steer",
  highContrast: false,
  reduceMotion: false,
  relaxedSpacing: false,
  underlineLinks: false,
  notifications: false,
  timeFormat: "12h",
  handsFree: false,
};

export function readPrefs(): AccessibilityPrefs {
  try {
    const theme = localStorage.getItem("jarvis-theme");
    const textSize = localStorage.getItem("jarvis-text-size");
    const responseMode = localStorage.getItem("jarvis-response-mode");
    const busySendMode = localStorage.getItem("jarvis-busy-send-mode");
    return {
      theme: theme === "dark" || theme === "light" ? theme : "system",
      textSize: textSize === "lg" || textSize === "xl" ? textSize : "default",
      responseMode: responseMode === "blocks" ? "blocks" : "streamed",
      busySendMode: busySendMode === "queue" ? "queue" : "steer",
      highContrast: (localStorage.getItem("jarvis-contrast") ?? (systemContrast() ? "high" : "")) === "high",
      reduceMotion: localStorage.getItem("jarvis-motion") === "reduce",
      relaxedSpacing: localStorage.getItem("jarvis-spacing") === "relaxed",
      underlineLinks: localStorage.getItem("jarvis-underline-links") === "always",
      notifications: localStorage.getItem("jarvis-notifications") === "on",
      timeFormat: localStorage.getItem("jarvis-time-format") === "24h" ? "24h" : "12h",
      handsFree: localStorage.getItem("jarvis-hands-free") === "on",
    };
  } catch {
    return { ...DEFAULT_PREFS };
  }
}

/** The system asks every page for more contrast (`prefers-contrast: more`). */
export function systemContrast() {
  return typeof matchMedia === "function" && matchMedia("(prefers-contrast: more)").matches;
}

export function applyPrefs(prefs: AccessibilityPrefs): void {
  const root = document.documentElement;
  const meta = document.querySelector<HTMLMetaElement>('meta[name="color-scheme"]');
  const themeMetas = document.querySelectorAll<HTMLMetaElement>('meta[name="theme-color"]');

  if (prefs.theme === "dark" || prefs.theme === "light") {
    root.dataset.theme = prefs.theme;
    if (meta) meta.setAttribute("content", prefs.theme);
    const tc = prefs.theme === "dark" ? "#11100e" : "#f6f5f3";
    themeMetas.forEach((m) => m.setAttribute("content", tc));
    try { localStorage.setItem("jarvis-theme", prefs.theme); } catch { /* ignore */ }
  } else {
    delete root.dataset.theme;
    if (meta) meta.setAttribute("content", "light dark");
    themeMetas.forEach((m) => {
      const media = m.getAttribute("media") || "";
      if (media.includes("dark")) m.setAttribute("content", "#11100e");
      else if (media.includes("light")) m.setAttribute("content", "#f6f5f3");
    });
    try { localStorage.removeItem("jarvis-theme"); } catch { /* ignore */ }
  }

  const syncFlag = (attr: string, key: string, val: string | null) => {
    if (val) {
      root.dataset[attr] = val;
      try { localStorage.setItem(key, val); } catch { /* ignore */ }
    } else {
      delete root.dataset[attr];
      try { localStorage.removeItem(key); } catch { /* ignore */ }
    }
  };

  syncFlag("textSize", "jarvis-text-size", prefs.textSize === "default" ? null : prefs.textSize);
  syncFlag("responseMode", "jarvis-response-mode", prefs.responseMode === "blocks" ? "blocks" : null);
  syncFlag("busySendMode", "jarvis-busy-send-mode", prefs.busySendMode === "queue" ? "queue" : null);
  // "normal" is kept only where the system asks for more contrast and the viewer turned it off here.
  syncFlag("contrast", "jarvis-contrast", prefs.highContrast ? "high" : systemContrast() ? "normal" : null);
  syncFlag("motion", "jarvis-motion", prefs.reduceMotion ? "reduce" : null);
  syncFlag("spacing", "jarvis-spacing", prefs.relaxedSpacing ? "relaxed" : null);
  syncFlag("underlineLinks", "jarvis-underline-links", prefs.underlineLinks ? "always" : null);
  syncFlag("notifications", "jarvis-notifications", prefs.notifications ? "on" : null);
  syncFlag("timeFormat", "jarvis-time-format", prefs.timeFormat === "24h" ? "24h" : null);
  syncFlag("handsFree", "jarvis-hands-free", prefs.handsFree ? "on" : null);
}

/** Whether this browser lets the page notify; each browser is asked on its own. */
export type NotifyPermission = NotificationPermission | "unsupported";
export const notifyPermission = (): NotifyPermission => typeof Notification === "undefined" ? "unsupported" : Notification.permission;

export function nextTheme(current: ThemeMode): ThemeMode {
  const order: ThemeMode[] = ["system", "dark", "light"];
  return order[(order.indexOf(current) + 1) % order.length];
}

export function prefersReducedMotion(prefs: AccessibilityPrefs): boolean {
  return prefs.reduceMotion || window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

export function isValidTextSize(v: string): v is TextSizeMode {
  return v === "default" || v === "lg" || v === "xl";
}

export function isValidResponseMode(v: string): v is ResponseMode {
  return v === "streamed" || v === "blocks";
}

export function isValidBusySendMode(v: string): v is BusySendMode {
  return v === "steer" || v === "queue";
}

/** One yes-or-no the page remembers in this browser; storage may be blocked. */
export function readFlag(key: string): boolean {
  try { return localStorage.getItem(key) === "1"; } catch { return false; }
}

export function writeFlag(key: string, on: boolean): void {
  try { if (on) localStorage.setItem(key, "1"); else localStorage.removeItem(key); } catch { /* It lasts for this page. */ }
}
