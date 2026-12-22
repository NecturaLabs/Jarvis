import { expect, test } from "bun:test";
import speechBurst from "@contracts/cases/speech_burst.json";
import stepLogs from "@contracts/cases/step_log.json";
import questionCases from "@contracts/cases/questions.json";
import wav from "@contracts/cases/wav.json";
import words from "@contracts/cases/words.json";
import { wake_listen } from "@contracts/limits.json";
import messages from "@contracts/messages.json";
import { splitQuestions } from "../src/components/Clarification";
import { isDiscordId, isEmail } from "../src/lib/access";
import { provisionalTitle, validateChatTitle } from "../src/lib/chatTitles";
import { parseTokens } from "../src/lib/contextMeter";
import { applyOperationEvent, compactionNote, resumedNote, settleOperations } from "../src/lib/operationActivity";
import { addAnswer, queueFromEvent, sendNowAnswer, steerAnswer } from "../src/lib/queueView";
import { formatReplyTiming } from "../src/lib/replyTiming";
import { initialRun, reduceRun } from "../src/lib/runState";
import { writeWav } from "../src/lib/sound";
import { parseInlines } from "../src/markdown/parse";
import { sentTime } from "../src/lib/sentTime";
import { byteWords, resetTime, tokenWords, usedWords, waitWords } from "../src/lib/usage";
import { VAD_CHUNK, VadBurstGate, vadConfig, wakeExpected, type GateEvent } from "../src/lib/wakeModel";
import type { StepItem, StreamEvent, TimeFormat } from "../src/types";

// The same case files run against the terminal client or the server, so both sides agree.

test("bursts of speech start and end as in the terminal client", () => {
  for (const { vad, safe } of speechBurst.tuning) {
    if (safe) expect(vadConfig(vad)).toMatchObject(vad);
    else expect(() => vadConfig(vad)).toThrow();
  }
  const shown = (events: GateEvent[]) => {
    const heard = events.filter((event) => event.type === "audio").length;
    if (events[0]?.type === "burst_start") return `start with ${heard}`;
    return events.at(-1)?.type === "burst_end" ? "end" : heard ? "speech" : "quiet";
  };
  for (const { vad, scores, chunks } of speechBurst.bursts) {
    const gate = new VadBurstGate(vadConfig(vad));
    expect(scores.map((score) => shown(gate.feed(new Int16Array(VAD_CHUNK), score)))).toEqual(chunks);
  }
});

test("speech longer than the server takes in one burst goes on in the next, none of it lost", () => {
  const gate = new VadBurstGate();
  const sent: [string, number][] = [];
  let heard = 0;
  for (let i = 0; i < speechBurst.long.chunks; i++) {
    for (const event of gate.feed(new Int16Array(VAD_CHUNK), 1)) {
      if (event.type === "audio") heard += 1;
      else sent.push([event.type, heard]);
    }
  }
  expect(sent).toEqual(speechBurst.long.sent as [string, number][]);
  expect(heard).toBe(speechBurst.long.chunks);
});

test("a wake word is believed only just after speech was sent", () => {
  expect(wakeExpected(null, 0)).toBe(false);
  expect(wakeExpected(1000, 1000 + wake_listen.after_burst_s * 1000 - 1)).toBe(true);
  expect(wakeExpected(1000, 1000 + wake_listen.after_burst_s * 1000)).toBe(false);
});

for (const { about, events, rows, end } of stepLogs) {
  test(`steps read alike live and saved: ${about}`, () => {
    let steps: StepItem[] = [];
    for (const event of events) steps = applyOperationEvent(steps, { type: "step", ...event } as StreamEvent);
    if (end) steps = settleOperations(steps, end === "stopped");
    expect(JSON.parse(JSON.stringify(steps))).toEqual(rows);
  });
}

test("the page reads the server's messages as the contract gives them", () => {
  const { run, answer } = messages;
  const full = (type: keyof typeof run) => ({ type, ...run[type].required, ...run[type].optional }) as StreamEvent;
  const after = (type: keyof typeof run) => reduceRun(initialRun(), full(type), 0);
  expect(after("run").run).toEqual({ chat: "id", title: "Rain", started_at: 1.5, request: "id" });
  expect(after("queued").queuedPlace).toBe(1);
  expect(after("model_wait").modelBusySince).toBe(0);
  expect(after("progress").compacting).toBe("Compacting the conversation");
  expect(after("todos").todos).toEqual([{ content: "Look", status: "pending", activeForm: "Looking" }]);
  expect(after("context").context).toMatchObject({ used: 10, window: 100 });
  expect(after("done").turns).toBe(1);
  expect(queueFromEvent(full("queue"))).toEqual({ items: [{ id: "id", text: "Then Saturday", kind: "compact" }], held: false });

  const queue = { items: [{ id: "id", text: "Then Saturday", kind: "compact" }], held: false } as const;
  const started = { chat: "id", request: "id" };
  expect(steerAnswer(answer["/api/steer"].required)).toEqual({ kind: "joined" });
  expect(steerAnswer({ ...answer["/api/steer"].optional, steered: false })).toEqual({ kind: "queued", chat: "id", queue });
  expect(addAnswer({ ...answer["/api/queue/add"].required, ...answer["/api/queue/add"].optional })).toEqual({ chat: "id", queue, run: started });
  const { run: begun, interrupted, steered } = answer["/api/queue/send"].optional;
  const send = answer["/api/queue/send"].required;
  expect(sendNowAnswer({ ...send, run: begun })).toEqual({ kind: "run", run: started, queue });
  expect(sendNowAnswer({ ...send, interrupted })).toEqual({ kind: "interrupted", queue });
  expect(sendNowAnswer({ ...send, steered })).toEqual({ kind: "steered", queue });
});

test("numbers, sizes and times read as in the terminal client and from the server", () => {
  for (const [count, text] of words.tokens as [number, string][]) {
    expect(tokenWords(count)).toBe(text);
    if (count < 1e6) expect(Math.abs(parseTokens(text)! - count)).toBeLessThanOrEqual(50);
  }
  for (const [count, text] of words.bytes as [number, string][]) expect(byteWords(count)).toBe(text);
  for (const [used, limit, text] of words.used as [number, number, string][]) expect(usedWords({ used, limit })).toBe(text);
  for (const [seconds, text] of words.wait as [number, string][]) expect(waitWords(seconds)).toBe(text);
  for (const { now, resets, clock, text } of words.reset) {
    expect(resetTime(Date.parse(resets) / 1000, Date.parse(now) / 1000, clock as TimeFormat)).toBe(text);
  }
  for (const { now, at, clock, text } of words.said) {
    expect(sentTime(Date.parse(at), new Date(now), "en-US", clock as TimeFormat).short).toBe(text);
  }
  for (const { seconds, tokens_per_second, text } of words.reply) {
    expect(formatReplyTiming(seconds, tokens_per_second).replace("\u00a0", " ")).toBe(text);
  }
});

test("the log's own lines read alike live and saved", () => {
  for (const { event, text } of words.note) {
    const note = event.type === "resumed" ? resumedNote() : compactionNote(event.before!, event.after!, event as StreamEvent);
    expect(note.label).toBe(text);
  }
});

test("a chat has the title the server gives it", () => {
  for (const [message, title] of words.title as [string, string][]) expect(provisionalTitle(message)).toBe(title);
  expect(validateChatTitle(" Rain\u200b in\n May ")).toBe("Rain in May");
  expect(() => validateChatTitle("é".repeat(73))).toThrow("72");
});

test("questions at the end of a reply are found as in the terminal client", () => {
  for (const { reply, before, questions } of questionCases) {
    expect(splitQuestions(reply)).toEqual({ before, questions: questions.map(([title, options]) => ({ title, options })) } as never);
  }
});

test("stars between digits are never emphasis", () => {
  for (const [text, value] of words.stars) expect(parseInlines(text)).toEqual([{ type: "text", value }]);
});

test("a recording is written as the server writes one", async () => {
  const file = new Uint8Array(await writeWav(Int16Array.from(wav.samples)).arrayBuffer());
  expect(Buffer.from(file).toString("base64")).toBe(wav.base64);
});

test("an account is checked as the server checks it", () => {
  for (const good of ["a.b+c@example.org", "A@Example.org"]) expect(isEmail(good)).toBe(true);
  for (const bad of ["a@b", "a b@example.org", "é@example.org", "a@example.org.", `${"a".repeat(250)}@b.org`]) expect(isEmail(bad)).toBe(false);
  expect([isDiscordId("123"), isDiscordId("12a"), isDiscordId("1".repeat(33))]).toEqual([true, false, false]);
});
