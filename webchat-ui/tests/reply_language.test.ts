import { expect, test } from "bun:test";
import { detectReplyLanguage, formatDuration, replyLabels } from "../src/lib/replyLanguage";
import { sentTime } from "../src/lib/sentTime";

test("the script names the language where only one language writes it", () => {
  expect(detectReplyLanguage("שלום, מה שלומך היום?")).toBe("he");
  expect(detectReplyLanguage("مرحبا، كيف حالك؟")).toBe("ar");
  expect(detectReplyLanguage("Привет, как дела?")).toBe("ru");
  expect(detectReplyLanguage("今日はいい天気ですね。")).toBe("ja");
  expect(detectReplyLanguage("今天天气很好。")).toBe("zh");
  expect(detectReplyLanguage("오늘 날씨가 좋네요.")).toBe("ko");
  expect(detectReplyLanguage("आज मौसम अच्छा है।")).toBe("hi");
});

test("Latin text is told apart by its common words, English when it cannot be", () => {
  expect(detectReplyLanguage("El clima de hoy es muy bueno para salir con los amigos.")).toBe("es");
  expect(detectReplyLanguage("Le temps est beau et je pense que vous allez sortir.")).toBe("fr");
  expect(detectReplyLanguage("Das Wetter ist heute schön und ich gehe mit den Kindern raus.")).toBe("de");
  expect(detectReplyLanguage("The weather is nice today and you should go out.")).toBe("en");
  expect(detectReplyLanguage("OK")).toBe("en");
  expect(detectReplyLanguage("")).toBe("en");
});

test("code, links and English words inside a reply do not change its language", () => {
  const reply = "הנה הפקודה:\n```bash\nls -la /tmp && echo the end of the list is here\n```\nזה יציג את כל הקבצים בתיקייה, כולל הנסתרים. https://example.com/the/docs/for/this";
  expect(detectReplyLanguage(reply)).toBe("he");
});

test("durations read in the language's own units", () => {
  expect(formatDuration(2.4, "en")).toBe("2.4s");
  expect(formatDuration(0, "en")).toBe("0s");
  expect(formatDuration(130.34, "en")).toBe("2m 10.34s");
  expect(formatDuration(2, "en", { tenths: true })).toBe("2.0s");
  expect(formatDuration(65.4, "en", { tenths: true })).toBe("1m 5s");
  // Hebrew and Arabic spell their units out, joined as the language joins them.
  expect(formatDuration(2.4, "he")).toBe("2.4 שניות");
  expect(formatDuration(3, "he", { tenths: true })).toBe("3 שניות");
  expect(formatDuration(260, "he")).toBe("4 דקות ו-20 שניות");
  expect(formatDuration(120, "he")).toBe("שתי דקות");
  // One is said without its number, and the spelling is the full one.
  expect(formatDuration(0, "he")).toBe("0 שניות");
  expect(formatDuration(1.14, "he")).toBe("1.14 שניות");
  expect(formatDuration(1, "he")).toBe("שנייה");
  expect(formatDuration(61, "he")).toBe("דקה ושנייה");
  expect(formatDuration(3725, "he")).toBe("שעה, שתי דקות ו-5 שניות");
  expect(formatDuration(62, "ar")).toBe("دقيقة وثانيتين");
  expect(formatDuration(260, "ar")).toBe("4 دقائق و20 ثانية");
  expect(replyLabels("he").doneIn(formatDuration(2.4, "he"))).toBe("לקח 2.4 שניות");
});

test("a sent time reads like a chat app's: the time today, Yesterday, then the date", () => {
  const now = new Date(2026, 11, 9, 12, 0);
  expect(sentTime(new Date(2026, 11, 9, 6, 45).getTime(), now, "en-US").short).toBe("6:45 AM");
  expect(sentTime(new Date(2026, 11, 8, 18, 5).getTime(), now, "en-US").short).toBe("Yesterday 6:05 PM");
  expect(sentTime(new Date(2026, 11, 7, 6, 45).getTime(), now, "en-US").short).toBe("Dec 7, 6:45 AM");
  expect(sentTime(new Date(2025, 11, 7, 6, 45).getTime(), now, "en-US").short).toBe("Dec 7, 2025, 6:45 AM");
  expect(sentTime(new Date(2026, 11, 9, 6, 45).getTime(), now, "en-US").full).toBe("Wednesday, December 9, 2026 at 6:45 AM");
});

test("durations carry rounded seconds into hours, including spelled-out units", () => {
  expect(formatDuration(3599.4, "en", { tenths: true })).toBe("59m 59s");
  expect(formatDuration(3599.6, "en", { tenths: true })).toBe("1h");
  expect(formatDuration(3600, "en")).toBe("1h");
  expect(formatDuration(3723.45, "en")).toBe("1h 2m 3.45s");
  expect(formatDuration(10800, "he")).toBe("3 שעות");
  expect(formatDuration(10800, "ar")).toBe("3 ساعات");
});
