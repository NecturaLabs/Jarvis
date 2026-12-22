import { expect, test } from "bun:test";
import speechBurst from "@contracts/cases/speech_burst.json";
import { VAD_CHUNK, VadBurstGate, vadConfig, type GateEvent } from "../src/lib/wakeModel";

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
