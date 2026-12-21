import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { Clarification, questionsFor, responseFor } from "../src/components/Clarification";

const text = "Which motion?\n1. Nod (Recommended)\n2. Wave\n3. Blink";

test("only a complete clarification becomes a picker", () => {
  for (const plain of ["Done.", text.slice(0, -9), text.replace(" (Recommended)", ""), text + "\nExtra text"]) {
    expect(questionsFor(plain)).toEqual([]);
  }
  const questions = questionsFor(text + "\n\n" + text.replace("motion", "style"));
  expect(questions).toHaveLength(2);
  const html = renderToStaticMarkup(<Clarification questions={questions} send={() => {}} />);
  expect(html.match(/type="radio"/g)).toHaveLength(6);
  expect(html.match(/checked=""/g)).toHaveLength(2);
  expect(html.indexOf("(Recommended)")).toBeLessThan(html.indexOf("Wave"));
  expect(html.indexOf("Blink")).toBeLessThan(html.indexOf("Describe"));
  const data = new FormData();
  data.set("choice0", "Nod");
  data.set("text0", "  Tilt  ");
  data.set("choice1", "Wave");
  expect(responseFor(questions, data)).toBe("Which motion? Tilt\nWhich style? Wave");
});

test("settings require a complete allowlisted proposal and never write during render", async () => {
  const { readSetting, SettingRequest } = await import("../src/components/SettingRequest");
  const { DEFAULT_PREFS } = await import("../src/lib/preferences");
  for (const invalid of ["Setting: admin = true", "Setting: __proto__ = true", "Setting: theme = bad", "Setting: handsFree = yes", "Text\nSetting: theme = dark"]) {
    expect(readSetting(invalid)).toBeNull();
  }
  const request = readSetting("Setting: theme = dark")!;
  const reject = () => { throw new Error("unexpected write"); };
  const controls = { prefs: DEFAULT_PREFS, effort: "high" as const, profile: null, load: reject, apply: reject, changeEffort: reject, save: reject };
  const html = renderToStaticMarkup(<SettingRequest request={request} controls={controls} />);
  expect(html).toContain("Change to dark");
  expect(html).toContain("Apply change");
  expect(readSetting("Setting: personality = reset")?.profile).toBe(true);
  expect(readSetting("Setting: voice = show")?.profile).toBe(true);
});
