import { expect, test } from "bun:test";
import { messageSentAt, sentTime } from "../src/lib/sentTime";

const now = new Date(2026, 11, 9, 12, 0);
const morning = new Date(2026, 11, 9, 4, 54).getTime();

test("the 12-hour clock is the default and says AM or PM even where the locale counts to 24", () => {
  for (const locale of ["en-US", "en-GB", "en-IL", "de-DE"]) {
    expect(sentTime(morning, now, locale).short).toMatch(/4:54\s?(AM|am|a\.m\.)/);
  }
  expect(sentTime(new Date(2026, 11, 8, 16, 5).getTime(), now, "en-GB").short).toMatch(/^Yesterday 4:05\s?pm$/i);
});

test("the 24-hour clock counts to 23 with no AM or PM, in the title too", () => {
  const evening = new Date(2026, 11, 9, 16, 54).getTime();
  const { short, full } = sentTime(evening, now, "en-US", "24h");
  expect(short).toBe("16:54");
  expect(full).toBe("Wednesday, December 9, 2026 at 16:54");
  expect(sentTime(morning, now, "en-US", "24h").short).toBe("04:54");
});

test("a message whose reply is taken up again keeps the time it was sent", () => {
  expect(messageSentAt(undefined, 9_000)).toBe(9_000);
  expect(messageSentAt({ startedAt: 5 }, 9_000)).toBe(5_000);
  expect(messageSentAt({ startedAt: 5, sent: 4_200 }, 9_000)).toBe(4_200);
});
