import { expect, test } from "bun:test";
import { formatDiskSize } from "../src/lib/api";

test("disk size distinguishes a small positive amount from zero", () => {
  expect(formatDiskSize(1234)).toBe("1.2\u00a0KB");
  expect(formatDiskSize(0)).toBe("0\u00a0B");
});
