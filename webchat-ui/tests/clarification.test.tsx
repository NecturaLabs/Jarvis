import { expect, test } from "bun:test";
import { renderToStaticMarkup } from "react-dom/server";
import { answersIn, Clarification, questionsFor, responseFor } from "../src/components/Clarification";

const text = "Which motion?\n1. Nod (Recommended)\n2. Wave\n3. Blink";

test("only a complete clarification becomes a picker", () => {
  for (const plain of ["Done.", text.slice(0, -9), text.replace(" (Recommended)", ""), text + "\nExtra text"]) {
    expect(questionsFor(plain)).toEqual([]);
  }
  const questions = questionsFor(text + "\n\n" + text.replace("motion", "style"));
  expect(questions).toHaveLength(2);
  expect(questionsFor("Which motion?\n\n1. Nod (Recommended)\n2. Wave\n3. Blink")).toHaveLength(1);
  const html = renderToStaticMarkup(<Clarification questions={questions} send={() => {}} />);
  expect(html.match(/type="radio"/g)).toHaveLength(6);
  expect(html.match(/checked=""/g)).toHaveLength(2);
  expect(html.indexOf("(Recommended)")).toBeLessThan(html.indexOf("Wave"));
  expect(html.indexOf("Blink")).toBeLessThan(html.indexOf("Describe"));
  const data = new FormData();
  data.set("choice0", "Nod");
  data.set("text0", "  Tilt  ");
  data.set("choice1", "Wave");
  expect(responseFor(questions, data)).toBe("Which motion? My answer: Tilt\nWhich style? My answer: Wave");
});

test("one answer is sent alone, unless it would read as a command", () => {
  const questions = questionsFor(text);
  for (const [answer, sent] of [["Nod", "Nod"], ["/clear", "Which motion? My answer: /clear"], ["!ls", "Which motion? My answer: !ls"]]) {
    const data = new FormData();
    data.set("choice0", answer);
    expect(responseFor(questions, data)).toBe(sent);
  }
});

test("a settled picker marks only what the next message answered, in either format", () => {
  const one = questionsFor(text);
  const two = questionsFor(text + "\n\nHow fast?\n1. Slow (Recommended)\n2. Medium\n3. Fast");
  expect(answersIn(one, "Wave")).toEqual(["Wave"]);
  expect(answersIn(one, "Which motion? Wave")).toEqual(["Wave"]);
  expect(answersIn(one, "Which motion? My answer: /clear")).toEqual(["/clear"]);
  expect(answersIn(two, "Which motion? Nod\nHow fast? Medium")).toEqual(["Nod", "Medium"]);
  expect(answersIn(two, "Which motion? My answer: Nod\nHow fast? My answer: Quite")).toEqual(["Nod", "Quite"]);
  for (const other of ["Forget it, tell me the time", "Which motion?", ""]) expect(answersIn(one, other)).toBeNull();
  expect(answersIn(two, "Which motion? Nod")).toBeNull();
});

test("a picker stays a picker after it is answered, while Jarvis is busy and beside a draft", async () => {
  Object.defineProperty(globalThis, "navigator", { value: { platform: "Linux", userAgent: "" }, configurable: true });
  const { MessageRow } = await import("../src/components/ChatView");
  const row = (props: object) => renderToStaticMarkup(
    <MessageRow msg={{ id: "a", role: "assistant", content: text, turn: 0 }} assistantName="Jarvis" speechEnabled={false}
      responseMode="blocks" reduceMotion isPlaying={false} isLoadingAudio={false} onTogglePlay={() => {}}
      onDismissNote={() => {}} onOpenLightbox={() => {}} onExpandVisual={() => {}} {...props} />);
  const live = row({ onAnswer: () => {} });
  expect(live).toContain("Send answer");
  expect(live).not.toContain("<fieldset disabled");
  for (const blocked of ["busy", "draft"]) {
    const held = row({ onAnswer: () => {}, blocked });
    expect(held).toContain("Send answer");
    expect(held).toContain("<fieldset disabled");
  }
  const answered = row({ answer: "Wave" });
  expect(answered).not.toContain("Send answer");
  expect(answered).not.toContain("1. Nod");
  expect(answered.match(/checked=""/g)).toHaveLength(1);
  expect(answered).toMatch(/checked="" value="Wave"|value="Wave"[^>]*checked=""/);
  expect(row({ answer: "What time is it?" })).not.toContain('checked=""');
  expect(row({ answer: "Which motion? Tilt" })).toContain(">Tilt</p>");
  const setting = row({ msg: { id: "b", role: "assistant", content: "Setting: theme = dark", turn: 0 }, answer: "Thanks" });
  expect(setting).toContain("theme · dark proposed");
  expect(setting).not.toContain("Apply");
});

test("settings require a complete allowlisted proposal and never write during render", async () => {
  const { readSetting, readSettings, SettingRequest } = await import("../src/components/SettingRequest");
  const { DEFAULT_PREFS } = await import("../src/lib/preferences");
  for (const invalid of ["Setting: admin = true", "Setting: __proto__ = true", "Setting: theme = bad", "Setting: handsFree = yes", "Text\nSetting: theme = dark"]) {
    expect(readSetting(invalid)).toBeNull();
    expect(readSettings(invalid)).toEqual([]);
  }
  const request = readSetting("Setting: theme = dark")!;
  const reject = () => { throw new Error("unexpected write"); };
  const controls = { prefs: DEFAULT_PREFS, effort: "high" as const, profile: null, load: reject, apply: reject, changeEffort: reject, save: reject };
  const html = renderToStaticMarkup(<SettingRequest request={request} controls={controls} />);
  expect(html).toContain("Change to dark");
  expect(html).toContain("Apply change");
  const multi = readSettings("Setting: theme = dark\nSetting: highContrast = true");
  expect(multi).toHaveLength(2);
  const multiHtml = renderToStaticMarkup(<SettingRequest requests={multi} controls={controls} />);
  expect(multiHtml).toContain("Change to dark");
  expect(multiHtml).toContain("Change to true");
  expect(multiHtml).toContain("Apply changes");
  expect(readSetting("Setting: personality = reset")?.profile).toBe(true);
  expect(readSetting("Setting: voice = show")?.profile).toBe(true);
  expect(readSettings("Setting: theme = dark\nSetting: theme = light")).toEqual([]);
});
