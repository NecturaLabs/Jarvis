import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { AccountUsage, LimitNotice, PersonalUsage, UsageBars, UsageView } from "../src/components/UsageView";
import type { Usage } from "../src/lib/usage";

const window = { used: 40, limit: 100, resets: null };
const usage: Usage = { tier: "T1", paused: false, five_hours: window, week: window };

test("a tester reads only their own limits, and the owner's page is of every account", () => {
  const own = renderToStaticMarkup(
    <AccountUsage value={{ data: usage, loading: false, updatedAt: 1, error: "", reload: async () => {} }}>
      <PersonalUsage />
    </AccountUsage>,
  );
  expect(own.match(/role="meter"/g)).toHaveLength(2);
  expect(own).not.toMatch(/<select|<button/);
  expect(renderToStaticMarkup(<UsageView />)).toContain('aria-label="Accounts"');
});

test("own usage that could not be read offers another attempt", () => {
  const html = renderToStaticMarkup(
    <AccountUsage value={{ data: null, loading: false, updatedAt: null, error: "Fixture failed", reload: async () => {} }}>
      <PersonalUsage />
    </AccountUsage>,
  );
  expect(html).toContain('role="alert"');
  expect(html).toContain("Fixture failed");
  expect(html).toMatch(/>Try again<\/button>/);
});

test("unlimited usage has four regular empty meters and no reset", () => {
  const reading = { used: 42000, limit: null, resets: 2000000000 };
  const html = renderToStaticMarkup(<UsageBars now={1000000000} usage={{
    tier:"T0", paused:false, five_hours:reading, week:reading, upload:reading, download:reading,
  }} />);
  expect(html.match(/aria-valuenow="0"/g)).toHaveLength(4);
  expect(html.match(/no limit/gi)).toHaveLength(4);
  expect(html).not.toMatch(/∞|resets/i);
});

test("a used-up limit says so in words, not only in red", () => {
  const bars = (used: number) => renderToStaticMarkup(<UsageBars now={0} usage={{
    tier: "T1", paused: false,
    five_hours: { used, limit: 100, resets: null }, week: { used: 1, limit: 100, resets: null },
  }} />);
  expect(bars(100)).toContain("Limit reached.");
  expect(bars(99)).not.toContain("Limit reached.");
});

test("a reached limit is said above the message box before a message is refused, and nothing is said below it", () => {
  const notice = (change: Partial<Usage>) => renderToStaticMarkup(
    <AccountUsage value={{ data: { ...usage, ...change }, loading: false, updatedAt: 1, error: "", reload: async () => {} }}>
      <LimitNotice onOpen={() => {}} />
    </AccountUsage>,
  );
  const spent = { used: 100, limit: 100, resets: null };
  expect(notice({})).toBe("");
  expect(notice({ five_hours: { used: 5, limit: null, resets: null } })).toBe("");
  expect(notice({ five_hours: spent })).toContain("You’ve reached your 5-hour limit.");
  expect(notice({ week: spent })).toContain("You’ve reached your weekly limit.");
  expect(notice({ paused: true })).toContain("The owner paused your access.");
  expect(notice({ week: spent })).toContain("See your limits");
});
