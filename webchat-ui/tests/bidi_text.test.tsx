import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { bidiWords, BidiText, joinPlain, readBidi } from "../src/components/BidiText";

const runs = (text: string) => bidiWords(text).filter((part) => part.kind === "run").map((part) => part.text);

test("a number keeps its unit, its sign and its order inside Hebrew", () => {
  expect(runs("טמפרטורה של 35 °C בחוץ")).toEqual(["35 °C"]);
  expect(runs("הספק של 5.8 kW, ובלילה (עד 10–20 GB/s)")).toEqual(["5.8 kW", "10–20 GB/s"]);
  expect(runs("ירד עד -7 °C (או -7) אתמול")).toEqual(["-7 °C", "-7"]);
  expect(runs("100 mg/dL או 9.8 m/s² או 35 m² או 120 mmHg")).toEqual(["100 mg/dL", "9.8 m/s²", "35 m²", "120 mmHg"]);
});

test("a file, a version and a phone number stay whole", () => {
  expect(runs("סיכום פגישה - טיוטה 2.docx")).toEqual(["2.docx"]);
  expect(runs("גרסה 18.2-beta יצאה")).toEqual(["18.2-beta"]);
  expect(runs("הטלפון +972-50-1234567 זמין")).toEqual(["+972-50-1234567"]);
  expect(runs("התקנת 7.9-inch display חדש")).toEqual(["7.9-inch display"]);
});

test("what a browser already orders by itself is left alone", () => {
  for (const text of ["לבית של 92 מ\"ר", "בשעה 10:30 בערב", "בשנת 2024 Alpha יצאה", "פי 3 יותר", "ראיתי את Alpha 6",
    "הקובץ Report 2.docx מוכן", "IMG_1234.jpg", "המודל Claude-3.5-sonnet", "כרטיס RTX 4090 24 GB", "עומס CPU 100%",
    "הפקודה kill -9 עצרה", "https://ex.com/2.docx", "מדפסת 3D printing", "5GB פנויים"]) {
    expect(runs(text)).toEqual([]);
  }
});

test("a prefix stays on the line of the word it belongs to", () => {
  expect(joinPlain(bidiWords("תיקון ב-React, בטופס"))).toEqual([
    { kind: "plain", text: "תיקון ", at: 0 }, { kind: "word", text: "ב-React,", at: 2 }, { kind: "plain", text: " בטופס", at: 3 },
  ]);
  expect(bidiWords("ב-5.8 kW")).toEqual([{ kind: "run", prefix: "ב-", text: "5.8 kW", at: 0 }]);
});

test("no letter is lost or added, and a long name may wrap", () => {
  for (const text of ["(הספק של 5.8 kW), ב-₪24,900 או -7 °C.", "ב-", "-7", "", "  2.docx\n סיכום ", "😀 35 °C"]) {
    expect(bidiWords(text).map((part) => (part.prefix ?? "") + part.text).join("")).toBe(text);
  }
  expect(renderToStaticMarkup(<BidiText text="5.8 kW at -7 °C in 2.docx" />)).toBe("5.8 kW at -7 °C in 2.docx");
  expect(renderToStaticMarkup(<BidiText text="עד 35 °C" />)).toBe('עד <span class="whitespace-nowrap"><bdi dir="ltr">35 °C</bdi></span>');
  expect(renderToStaticMarkup(<BidiText text="קובץ 2024-12-22_quarterly_planning_meeting.docx" />)).not.toContain("nowrap");
});

test("Latin words and numbers after a figure stay in their own order", () => {
  expect(runs("כונן 2 TB Samsung 990 PRO חדש")).toEqual(["2 TB Samsung 990 PRO"]);
  expect(runs("חיבור 10 Gbps USB 3.2 Gen 2 מהיר")).toEqual(["10 Gbps USB 3.2 Gen 2"]);
  expect(runs("הספק 5.8 kW (7 HP) בשיא")).toEqual(["5.8 kW (7 HP)"]);
  expect(runs("המודל 70B-instruct Llama 3, יצא")).toEqual(["70B-instruct Llama 3"]);
  expect(runs("בין 35 °C, 40 °C ל-45 °C - חם")).toEqual(["35 °C", "40 °C", "45 °C"]);
});

test("each line stands on its own, and none is joined to the next", () => {
  expect(runs("לקנות:\nכבל 5 m\nUSB hub\nמסך")).toEqual(["5 m"]);
  expect(runs("מידה 5\nm קטן")).toEqual([]);
  expect(runs("המכונית Tesla\n5.8 kW ביום")).toEqual(["5.8 kW"]);
});

test("the direction carries over from the words before", () => {
  expect(readBidi("הקובץ Report").flow).toBe("ltr");
  expect(readBidi(" 2.docx מוכן", { flow: "ltr" }).parts.some((part) => part.kind === "run")).toBe(false);
  expect(readBidi("עד 35 °C").flow).toBe("rtl");
});

test("other signs, the Hebrew hyphen and Arabic numbers", () => {
  expect(runs("כ־35 °C, בערך ~35 °C, עד <5 ms")).toEqual(["35 °C", "~35 °C", "<5 ms"]);
  expect(runs("الهاتف 050-1234567 متاح")).toEqual(["050-1234567"]);
});

test("while a reply streams, a word that was shown keeps its place or joins the one before", () => {
  const text = "הספק (35 °C) בבית, 5 months ואז \"2.docx\" עם 5.8 kW output, 10–20 GB חזק";
  const seen = new Set<number>();
  for (let end = 1; end <= text.length; end += 1) {
    const now = new Set(readBidi(text.slice(0, end), { growing: true }).parts.map((part) => part.at));
    const newest = text.slice(0, end).split(/(\s+)/).length - 1;
    for (const at of now) expect(seen.has(at) || at >= newest - 1).toBe(true);
    for (const at of now) seen.add(at);
    for (const at of [...seen]) if (!now.has(at)) seen.delete(at); // a joined word must not come back
  }
});

test("a long hostile text is read once", () => {
  for (const piece of ["1-", "1/", "-1", "1 kW ", "(1", "1a)", ")", "1 a, "]) {
    const start = performance.now();
    bidiWords("א 1a" + piece.repeat(40_000));
    expect(performance.now() - start).toBeLessThan(500);
  }
});
