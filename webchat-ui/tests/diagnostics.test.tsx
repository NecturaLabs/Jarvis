import { describe, expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { DiagnosticsSettings, loadOf } from "../src/components/DiagnosticsSettings";
import type { DiagnosticsData } from "../src/types";

const data: DiagnosticsData = {
  services: [{ id: "web", state: "available" }, { id: "model", state: "unavailable" }, { id: "hearing", state: "degraded" }],
  hardware: {
    cpu: { name: "Fixture CPU", percent: 12, cores: 8 },
    ram: { used: 3 * 1024 ** 3, total: 4 * 1024 ** 3 },
    gpu: { name: "Fixture GPU", vram_used: 95, vram_total: 100 },
  },
  recorded: {},
  terms: "1",
  version: "1.0.0",
};
const page = () => renderToStaticMarkup(<DiagnosticsSettings data={data} errorText="" />);

describe("Diagnostics", () => {
  test("each service says its state in words", () => {
    expect(page().replace(/<[^>]+>/g, "|")).toMatch(/Jarvis Web\|.*Available\|.*AI model\|.*Unavailable\|.*Speech to text\|.*Degraded/);
  });

  test("when Jarvis stops answering, the last reading is not shown as current", () => {
    const markup = renderToStaticMarkup(<DiagnosticsSettings data={data} errorText="Could not load." />);
    expect([...markup.matchAll(/data-state="(\w+)"/g)].map(([, state]) => state)).toEqual(["unavailable", "unknown", "unknown"]);
  });

  test("a machine's bar is coloured by how full it is", () => {
    expect([0, 69.9, 70, 89.9, 90, 100].map(loadOf)).toEqual(["low", "low", "mid", "mid", "high", "high"]);
    const loads = [...page().matchAll(/data-load="(\w+)"/g)].map(([, load]) => load);
    expect(loads).toEqual(["low", "mid", "high"]); // CPU, RAM, VRAM
  });

  test("a part that was not measured says so and has no bar", () => {
    expect(page()).toContain("Not measured");
  });

  test("leaves the workspace's size out", () => {
    expect(page()).not.toContain("files");
  });
});
