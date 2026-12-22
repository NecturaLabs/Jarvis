import { expect, test } from "bun:test";
import { watchCloseRequests, type Watcher } from "../src/lib/closeRequest";

const made: FakeWatcher[] = [];
class FakeWatcher implements Watcher {
  onclose: (() => void) | null = null;
  destroyed = false;
  constructor() { made.push(this); }
  destroy() { this.destroyed = true; }
}

test("Back closes what is open, and a window that stays open to ask something hears the next Back too", () => {
  let asked = 0;
  const stop = watchCloseRequests(FakeWatcher, () => { asked += 1; });
  made.at(-1)!.onclose!();
  made.at(-1)!.onclose!();
  expect(asked).toBe(2);
  expect(made).toHaveLength(3);
  stop();
  expect(made.at(-1)!.destroyed).toBe(true);
});

test("once the window is gone nothing listens for Back", () => {
  made.length = 0;
  let stop = () => {};
  stop = watchCloseRequests(FakeWatcher, () => stop());
  made[0].onclose!();
  expect(made).toHaveLength(1);
});
