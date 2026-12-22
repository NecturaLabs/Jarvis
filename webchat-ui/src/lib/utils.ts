import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

/** Join a number to its unit, so a line never breaks inside "7:43 AM", "1 h 59 min" or "41 visits". */
export function keepUnits(text: string): string {
  return text.replace(/(\d) (?=(?:AM|PM|[hd]|min|[KMGT]?B|days?|visits?|tokens)\b)/gi, "$1\u00a0").replace(/(\d\u00a0[hd]) (?=\d)/g, "$1\u00a0");
}

const RTL_CHAR = /[\u0591-\u07FF\u200F\u202B\u202E\uFB1D-\uFDFD\uFE70-\uFEFC]/;
const LTR_CHAR =
  /[A-Za-z\u00C0-\u00D6\u00D8-\u00F6\u00F8-\u02B8\u0300-\u0590\u0800-\u1FFF\u200E\u2C00-\uFB1C\uFE00-\uFE6F\uFEFD-\uFFFF]/;

/** Return "rtl" when the first strong directional character is RTL (e.g., Hebrew/Arabic), else "ltr". */
export function detectTextDir(text: string): "rtl" | "ltr" {
  for (const ch of text) {
    if (RTL_CHAR.test(ch)) return "rtl";
    if (LTR_CHAR.test(ch)) return "ltr";
  }
  return "ltr";
}
