import { expect, test } from "bun:test";
import { tooltipParts } from "../src/lib/tooltips";

test("a key named at the end of a title is shown as a key, and other brackets stay words", () => {
  expect(tooltipParts("Stop reply (Esc)")).toEqual({ label: "Stop reply", key: "Esc" });
  expect(tooltipParts("Previous image (Left arrow)")).toEqual({ label: "Previous image", key: "Left arrow" });
  expect(tooltipParts("Queue message (Ctrl+Enter)")).toEqual({ label: "Queue message", key: "Ctrl+Enter" });
  expect(tooltipParts("Budget (final)")).toEqual({ label: "Budget (final)" });
});
