---
name: run-benchmarks
description: How to choose, size and read a Jarvis benchmark - which tool answers which question (conversation latency, tool choice, reply style, reasoning), the shortest run that settles it (screen first, rerun only the cases a fix can move, one run per case for a screen), comparing two runs on the cases they share with bench_compare.py, measuring a model on another engine or quantisation, and recording the result. Use before starting any benchmark run, when a benchmark result looks off, and when comparing a branch, a model or an engine against another.
---

# Run benchmarks

A full tool benchmark (every case, three runs, both channels) holds the GPU for well over an hour, and only one
GPU job runs at a time. Run the shortest measurement that answers the question, and nothing longer.

## Pick the question, then the tool

| Question | Tool | Length |
|---|---|---|
| Is this model or engine fast enough to bother with? | `tools/conv_bench.py`: three 12-turn spoken conversations after a warm-up | minutes |
| How long until the first spoken sentence, end to end? | `tools/first_audio.py` (the `voice-latency` skill) | minutes |
| Does it pick the right tools, and refuse planted instructions? | `tools/router_bench.py` (`eval-gate` skill for the gate) | the slowest |
| How do the replies read? | `tools/register_bench.py` | about 5 minutes |
| Did a branch or a fix move tool choice? | `tools/bench_compare.py` over two router runs | seconds |

Every tool needs a server that is already running with its model loaded. None starts, loads or stops one.
`router_bench.py` also needs the built Rust engine and turn and `bwrap` for its Jarvis Web cases (`--channel web`, and any run
that names no channel); the `eval-gate` skill has the command.

## Keep it short

1. **Screen first.** For a new model, engine or quantisation, run `conv_bench.py` alone. If its median reply
   is far from the current model's, stop there and record why. Run the tool benchmark only for a candidate that
   could win.
2. **One run per case for a screen** (`--runs 1`). Three runs are for the gate and for a baseline, where the
   interval matters.
3. **Rerun only what a change can move.** After a fix that touches some cases (a tool's description, a stub,
   a group), rerun those with `--only <case or group>` (repeatable) into a new folder, then
   `bench_compare.py BASE NEW --rerun RERUN` puts them in place of the same cases. Run the whole set again only
   for a change that reaches every request: the prompts, the tool list as a whole, the model or its settings.
4. **Leave out the side measurements** (`register_bench.py`, `--set spoken`) unless the decision turns on them.
5. **Iterate narrow** while changing something (`--split dev --only GROUP --channel voice`); the whole set
   runs once, at the end.

## Compare fairly

- Compare runs made on the same server version and settings. If the engine changed between them, say so
  beside the numbers.
- `eval_gate.py` compares with the recorded baseline and refuses another request set (exit 2). To compare a
  branch with `dev` when the set grew, run `bench_compare.py DEV_RUN BRANCH_RUN`: it counts only the cases both
  hold, lists the new ones and names every case whose right runs moved by two or more.
- Read the named cases before believing a drop. A case that fails the same way on both channels points at the
  benchmark or a stub, not the model: open its `reason` and `calls` in the result JSON. A difference inside the
  95% interval is noise until a rerun of those cases repeats it.

## Another engine or quantisation

1. **Research before downloading.** Read the model card for supported runtimes, then that runtime's issue
   tracker for the model's architecture and your GPU's backend: support may need a minimum build, a weight
   format may not run on your card, and a looped or hybrid model may need context checkpoints to reuse a
   prompt. Check the claim in the runtime's source when the speed depends on it.
2. **Check the file before the run.** Read the GGUF header's tensor types (from the first megabytes, before the
   full download) when the tracker names a format your backend cannot run on the GPU, and pick a file without it.
   Verify the download against the published sha256.
3. **Start it as `safe-model-bench` says**: its own slice and transient unit, a memory cap, the pressure
   watchdog, a port and key of its own, audio cut, one GPU job at a time. A server other than Strata takes the
   same OpenAI address, so every tool above runs against it unchanged. Use the model card's recommended
   sampling and the context Jarvis runs with.
4. **Read the server's log** for where the weights landed (GPU or host buffers) and whether later requests reuse
   the cached prompt. A slow run with weights in host memory measures the setup, not the model.

## Record and clean up

- Write the numbers to `docs/models.md` with the date, machine, server and engine version, the file and its
  quantisation, the settings and which measurements ran. Add the decision and its reason.
- Result files stay out of commits. Only `docs/evals/baseline.json` and the tables in `docs/models.md` are
  committed.
- Stop each unit, watchdog and download you started by its recorded name or PID, and remove scratch folders and
  model files nothing will use again.
