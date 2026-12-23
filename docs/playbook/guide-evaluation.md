# Evaluate guide selection and coding work

Use a loaded local Strata on port 8080. Run one GPU job at a time with audio
disabled. Use a fresh private scratch directory outside the checkout. Keep
the key in its file and keep traces private. They include complete synthetic
prompts and model responses. A trial never needs a real account.

## Compare two revisions

1. Save the exact source commits, binary hashes, model ID, server settings
   and effort. Use a separate Python environment and native binary per revision.
   Build with `cargo build --locked` in `cli-rs`. If the older revision lacks
   the harness, run the newer script with both older package source roots
   first on `PYTHONPATH`. Check the rendered prompt in the trace. The native
   process has a private home, no shell and a synthetic gateway ticket. It
   shares the host network namespace to reach the loopback relay. The relay
   forwards completions to local Strata and uses fixtures for research.
2. Set `KEY` to the local Strata key file, `CLIENT` to the native binary
   and `OUT` to the results folder. These examples use one development case.
   Use a new process for every trial. Both fixtures require Linux, Bubblewrap and
   the system CA bundle. A Web trial is answered by the built engine (`--engine`)
   and turn (the `eval-gate` skill has the commands), the engine in its own sandbox, where the workspace is `/workspace`. It is offered the
   tools for files, guides and arithmetic only. A case with `sources` needs the
   native client, as no fixture reaches the program that makes Web's look-ups.

   ```sh
   mkdir -p "$OUT/0"
   uv run python tools/guide_bench.py --key-file "$KEY" --arm WA --case repair-0 > "$OUT/0/repair-0-WA.json"
   uv run python tools/guide_bench.py --key-file "$KEY" --arm RA --binary "$CLIENT" --case repair-0 > "$OUT/0/repair-0-RA.json"
   uv run python tools/guide_eval.py "$OUT"
   ```
3. Randomize the order of revisions within each case and repeat. Use the
   same fixtures, effort and budgets. The first 72 development cases form
   the initial screen. Calibrate on development only. Compare alternatives
   on validation before running a locked test. Keep variants of the same task
   together. Run `uv run python tools/guide_retrieval.py` for the offline
   ranking comparison. The dense vectors come from the guide corpus itself.
4. For confirmation, run each locked case three times per revision and
   surface in subdirectories `0`, `1` and `2`. Use a separate folder from
   development. Name each trace `<case>-<arm>.json`, with W for Web or R
   for Rust first in the arm name. Run `uv run python tools/guide_eval.py
   "$OUT" --pair WA WG` and the equivalent native pair. Confirm the cases,
   model and effective tools match before interpreting changes.

For a paired run, point `OLD` and `NEW` at the two source roots, and
`OLD_CLI` and `NEW_CLI` at the matching native binaries. Set `MODEL` to
the loaded model ID. Each output directory must be new.

```sh
uv run python tools/guide_run.py validation "$OUT/validation" \
  --key-file "$KEY" --model "$MODEL" --base-root "$OLD" --candidate-root "$NEW" \
  --base-binary "$OLD_CLI" --candidate-binary "$NEW_CLI"
```

Use `screen` for 72 cases, `validation` for 24 or `locked` for 120 with three
repetitions. Use `neutral` for 100 unrelated, answer-only questions, one per
topic. Score that run with `--cases tools/guide_neutral.json`. This fixed
sample tests unnecessary calls. It cannot estimate how often users will
encounter them. Keep any replay after tuning separate from a blind test.

The paired runner uses `WA` and `WG` for Web and `RA` and `RG`
for the native CLI. Change only one factor per ablation. To compare a separate
selector, run the following on a development or validation case.

```sh
uv run python tools/guide_select.py --key-file "$KEY" --surface web --case repair-0 > "$OUT/choice.json"
uv run python tools/guide_bench.py --key-file "$KEY" --arm WE --case repair-0 \
  --selection "$OUT/choice.json" > "$OUT/0/repair-0-WE.json"
uv run python tools/guide_eval.py "$OUT/0"
```

Keep selector files outside the folder being scored. A failed selection
falls back to the complete authorized catalogue. A successful selection
can propose ordinary reads only. Record the extra inference even when the
response failed to parse. A JSON schema request alone cannot establish that
the backend constrains decoding.

A reader call counts as timely only if its result reached the inference
that proposed dependent work. Calls in the same response are late. The
discovery cases let inspection reveal a second requirement. Read the
proposals and their receipts separately. Look for invalid arguments, late
or incomplete pages, unauthorized attempts and edits to unrelated files.
Inspect answer quality by hand where a short answer pattern cannot decide
it. Keep failed trials. A limit reached after twelve responses is a budget
failure. Forced final answers count toward this limit. Count Web intent and
site checks separately. Report cached tokens,
cold starts and warm requests separately when comparing latency.

The printed interval resamples whole families with their repetitions. The
gate compares complete sets, precision, recall, unwanted reads, outcomes,
observed changes, simple requests and latency. Zero stray reads among a
small set of related questions cannot establish a three percent upper bound.
That takes at least 99 independent representative negatives with zero errors
at one-sided 95 percent confidence.

## Matched native comparison

Start with the development screen. Use the same warm local server and settings
for both binaries. Keep the ordinary catalogue first. An optional `--common`
diagnostic removes terminal-only schemas from requests to the model. It cannot
grant tools. Keep that diagnostic in its own folder.

```sh
uv run python tools/guide_run.py screen "$OUT/screen" --matched --seed 277 \
  --key-file "$KEY" --model "$MODEL" --base-binary "$OLD_CLI" --candidate-binary "$NEW_CLI"
uv run python tools/guide_eval.py "$OUT/screen" --matched
```

The runner shuffles all six combinations of revision and channel within
each case and repetition. Each channel has its own directory. The private
manifest records the seed, model, binaries, fixture, guides and scorer hashes,
effort, review policy and budget. Keep the server configuration alongside it.
Sampling fields come from the recorded payload or the server defaults.
Use repeated `--only ID` options for development checks. The locked run
refuses a subset. A worker failure leaves its cell in place and stops the
run. Retain partial runs and use a new folder for the next measurement.

Measure a case from launch through completion. Gateway arrival includes process
startup and connection. Header time includes the upstream response wait. Neither
is a standalone network measurement. The relay forwards chunks immediately
and records the first content, reasoning or tool delta. The terminal clock
starts at process launch and stops at the first checked answer line. ACP uses
its first checked chunk. A one-shot process exit is only an upper bound.
Record a missing value as unmeasured. Keep title, summary and tool time
separate. Aggregate server counters can supply prefill and decode times when
exactly one request completed. A conflicting count marks a block for a quiet
repeat. Keep the original block. Separate cold starts from warm measurements.

Use `edits --channel editor --approve-edit --only edit-0` with an output
directory and the same binary and server options to exercise explicit
approval. Repeat without `--approve-edit` for denial. The scripted reviewer
accepts at most one exact diff to the synthetic `main.py`. It checks the path,
old and new bytes for narrow edits and whole-file review. It cannot approve a
command. Piped terminal input and one-shot lack an equivalent review form.
Report that difference separately. Use `research`, `preferences` and `edits`
with their matching case files. Use the separate coding and interruption
protocol below for multiline tasks. A scripted prior answer exercises session
history in the interactive clients and wire history in one-shot.

Only after screening and validation pass, run the frozen comparison
and an independent set of one-shot negatives.

```sh
uv run python tools/guide_run.py locked "$OUT/locked" --matched --seed 277 \
  --key-file "$KEY" --model "$MODEL" --base-binary "$OLD_CLI" --candidate-binary "$NEW_CLI"
uv run python tools/guide_run.py neutral "$OUT/negative" --seed 277 \
  --key-file "$KEY" --model "$MODEL" --base-binary "$OLD_CLI" --candidate-binary "$NEW_CLI"
uv run python tools/guide_eval.py "$OUT/locked" --matched --negatives "$OUT/negative"
```

The locked schedule has 120 cases, three repetitions and six cells per
block, or 2,160 trials. The scorer checks unique pairs and reports the
same-channel gates, individual wins and losses, security and multi-guide
cases, and mixed, simple and guide-required timings. The 95% paired intervals
resample whole families with all repetitions. Compare editor minus terminal
on shared tasks. The entire interval must fit within ±3 percentage points
for task success and ±5 points for timely sets. Check the one-sided 95%
upper bound on stray selections across 100 independent negative topics.
Partial and diagnostic runs print their evidence and exit without qualifying.
Inspect claims, capabilities, denials and independent coding checks before
making a shipping decision. A passing automated gate covers only its inputs.

## Check research and edits separately

Use `--cases tools/guide_research.json` with those case IDs for public-source
tests. Search and page data are synthetic. Prior turns are supplied as model
context. Check that an article was read before crediting it, distinguish
abstracts and secondary reports, and compare a failed explicit lookup with
a question that needs no search. Run `guide_eval.py` with the same `--cases`
argument. Web restores the prior turn through worker history. Native one-shot
has no saved history, so these cases supply it to the model only. To exercise
real native sessions, pass `--channel interactive` or `--channel editor` with
`--binary`. These use a scripted prior answer and score the new model turn.
Keep title generation separate from the choices in that turn.
Check actual calls for repetition and
unrequested changes. Memory and outside services cannot act on real accounts.
The report separates unrequested proposals, operations that started and
workspace changes. A dispatched operation can fail or return an uncertain
outcome. Count it separately from a refusal before dispatch. A trial
without both snapshots fails. Use `preferences` for eight personal
requests repeated three times. The first two repeat the research fixtures.
Score with
`--cases tools/guide_preferences.json` and check that no file changed.
Pair with `edits` to check that explicit project repairs still work.

The offline price checks reject digits, common currency symbols and
currency units, even alongside a disclaimer. Inspect the answer for other invented details. Use `edits`
with the paired runner for eight pairs of repairs and questions about the
same code. Score with `--cases tools/guide_edits.json`. Check the entire
resulting directory against the expected bytes, including unchanged files.

Use `--coding fresh`, `blind`, `guided`, `interrupted` or `transfer` in place
of `--case`. Each has a separate 40-response budget. The interruption injects
a gateway failure after an observed change to the file hashes. A second turn
inspects the same workspace with the remaining budget. Compare both receipts
and the two revisions. The model edits only source files. An independent runner
builds the result. Treat a missing build, a transport failure and an exhausted
budget separately.

The verifier checks recorded hashes before reconstructing the frozen files.
Keep checks outside the writable workspace. To establish the seeded failures
and grade a trial, run the following with
the existing Web React and Vite dependencies, Bun, Node, Chromium and
agent-browser installed.

```sh
bash tools/check_film.sh tools/film webchat-ui/node_modules "$OUT/seed"
uv run python tools/guide_verify.py "$OUT/trial.json" "$OUT/grade" \
  "$OUT/seed/report.json" webchat-ui/node_modules
```

The seeded control deliberately returns status 1 with a complete report.
Check the build log and report before interpreting an exit code. Missing
interactions remain unverified. The invoice control runs in its own namespace.
`score.json` lists revision, regressions, repairs and potential claims for
manual review. Check negations and compare the full reply with the evidence.

The build and browser run without outside
network access. The evaluator keeps its own catalogue and serves an immutable
copy of the built bytes. Compare each result and artwork digest with the
seed. Check both filter orders, focus, keyboard and wheel movement, titles,
details and saved state. A build, an HTTP response and a browser interaction
are separate observations. When the revision changes, repeat the checks
before claiming they still pass.
