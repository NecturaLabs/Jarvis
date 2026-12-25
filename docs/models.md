# Models and voices

What Jarvis loads, where each file goes, what it costs in time and what licence it carries. `jarvisctl doctor`
points here when a file is missing. Licences are taken from package metadata, from the licence field Jarvis
pins beside each model's sha256 (`packages/jarvis-host/src/jarvis_host/models.py`), or from a file shipped in the wheel; where nothing
was checked it says so.

## The model

Jarvis serves whichever model Strata's own run config names (`strata.run_config`, the
`strata-<model>.json` that `strata launch` writes): the model, its engine, flags, tokenizer and picture
reader come from that file, and Jarvis adds only its limits ([configuration.md](configuration.md#strata-where-and-how-strata-runs)).
To change models, run `strata launch` for the new one once (it downloads the files and writes the run
config; stop the server it starts), then `jarvisctl setup --run-config <its file>` and `jarvisctl restart`.
The files live outside the repository, wherever Strata's data folder puts them. `jarvisctl setup` refuses a
run config that names a file that is gone. The reference machine for every number below: RX 7900 XT
(20 GB), 64 GB RAM, Strata 0.2.20 (engine 0.1.66), unless a row says otherwise.

| Model | Engine | Files | Licence | Beside a game (8 GiB of VRAM) |
|---|---|---|---|---|
| **Qwen4-35B-A3B** UD-Q4_K_XL / UD-IQ4_XS / UD-IQ3_XXS (Unsloth), 256 experts, 3B active | `strata-q4-lite` | 36.2 / 32.0 / 28.7 GB (two shards incl. shared 11.5 GB PLE), plus `mmproj-BF16.gguf` (903 MB) | Apache-2.0 | Works (`UD-Q4_K_XL` chosen 2026-12-06, `UD-Q8_K_XL` and then `UD-Q6_K_XL` on 2026-12-08; measured below) |
| **Qwen3.8-Flash-Next** IQ2_XS (ISTA-DASLab), 512 experts, about 6B active per token | `strata-engine` | 68 GB, plus its picture reader and DFlash2 drafter | Qwen Community License 1.0 | Works: measured below |
| **Inkling 2 Mini** SQ-15 (Thinking Machines), 128 experts, 3.4B active | `strata-inkling` | 15 GB with its picture reader | Apache-2.0 | Too slow: measured below |
| **Qwen3.6-35B-A3B** UD-Q4_K_XL (Unsloth), 256 experts, 3B active | `strata-engine` | 22.9 GB, plus `mmproj-F16.gguf` | Apache-2.0 | Works: the figures under Latency |

- **Qwen3.8-Flash-Next** with `strata.vram_reserve_mib = 12000` (measured 2026-11-23, Jarvis's own
  profile from Strata's run config): the engine held 7.95 GiB of VRAM and 35.5 GiB of RAM; a request with
  two tool calls took 0.65 to 0.9 s once loaded, writing 60 to 71 tokens per second; the second request
  reused 329 of its 336 prompt tokens, because this engine keeps Jarvis's shared prefix (`strata_prefix`)
  between requests; loading took 13 to 17 s with the files in the OS cache. With Strata's own defaults it
  took all 20 GB of VRAM. Under the Strata unit's limits it needs `strata.memory_max = "44G"`, now the default: at the former default
  40G the unit sat at the mark with 35.1 GiB of its own memory and the rest file cache trimmed 2,096 times in
  a few requests; at 44G it never reached the mark (peak 38.2 GiB with a picture read). A picture of a red
  square was read as "Red" in 0.7 to 0.9 s. Its licence allows personal and commercial use, asks for the notice to be kept,
  and needs a separate licence only for a hosted model service or an AI work assistant offered to others;
  Jarvis uses it locally and ships none of its files (checked against the model's `LICENSE` on
  2026-11-23).
- **Inkling 2 Mini** with `strata.expert_vram_gib = 4` (measured 2026-11-23): 7.4 GiB of VRAM and 8 GiB of
  RAM, but 6 to 7 tokens per second and 17 s for the same request, and no prompt reuse between requests
  (Strata issue [#6764](https://github.com/Niko1221/Strata/issues/6764)). With all its experts on the card
  (12.3 GB, Strata's default) it wrote 70 tokens per second in 1.6 s, which leaves no room for a game.
  Its engine is three days old in this release, with open issues that touch Jarvis: hidden thinking in a
  reply ([#6675](https://github.com/Niko1221/Strata/issues/6675)) and long prompts failing on RDNA3 cards
  ([#6835](https://github.com/Niko1221/Strata/issues/6835)). Measured against Qwen on 2026-12-04 with all its
  experts on the card, it was about eleven times slower per reply and no more accurate
  ([Inkling 2 Mini against Qwen3.8-Flash-Next](#inkling-2-mini-against-qwen38-flash-next)).
- **Qwen3.6-35B-A3B** was the model until 2026-11-23; its profile used to be built by Jarvis itself. Its
  latency and memory are below.

### The coding model

Coding mode ([configuration](configuration.md#coding-coding-mode)) serves the run config
`strata.coding_run_config` names. The choice for the reference machine is **Qwen3.8-Flash-Next Coder**
IQ1_M (ISTA-DASLab, Strata's `coder` family): Qwen3.8-Flash-Next with 256 of each layer's 512 experts
kept, the ones code, tool use and pictures route to, stored at about 3.5 bits. Chosen on 2026-11-26 from
what the sources below say; installed on the reference machine on 2026-11-27, **not yet loaded or measured
there**.

Strata runs only the architectures its engines implement (`qwen4exp`, `qwen35moe`, Inkling's two and
Hy4-Flash), so a general coding GGUF is not a candidate
([`strata_control/models.py`](https://github.com/Niko1221/Strata/blob/main/terminal/strata_control/models.py),
read 2026-11-26). All scores are the vendors' or quantisers' own; no independent coding leaderboard lists
any of these models.

| Candidate | Coding scores | RAM for experts | Why, or why not |
|---|---|---|---|
| **Coder IQ1_M** | SWE-bench Verified 79.20 against 82.80 for the full model, LiveCodeBench v6 87.43 against 87.43, both at the highest thinking effort ([ISTA-DASLab's card](https://huggingface.co/ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-Coder-GGUF), rebuilt 2026-10-17) | 23.4 GB | The only file here with SWE-bench Verified measured on the file itself; 12 GB less RAM than the usual model, the tight resource beside a game; same engine, chat template and tool calls as the usual model. Weaker outside code by its card's own words, which is why it is not the everyday model |
| Qwen3.8-Flash-Next IQ2_XS (the usual model) | LiveCodeBench v6 83.43 ([ISTA-DASLab's card](https://huggingface.co/ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF)); DeepSWE 1.1 39.8 against 55.8 for the full model on [Unsloth's chart](https://huggingface.co/unsloth/Qwen3.8-Flash-Next-GGUF) | 35.5 GB | Loses most on agentic coding at 2 bits |
| Qwen3.8-Flash-Next IQ3_XXS, IQ3_S, Unsloth UD-IQ2_XS and up | LiveCodeBench v6 86.29 and 86.86 (ISTA); UD-IQ2_XS DeepSWE 58.4 on Unsloth's own chart | 42 to 50 GB | Closest to the full model, but leaves a 64 GB PC no room beside a game; worth measuring for use without one |
| Qwen3.6-35B-A3B | SWE-bench Verified 73.4 ([Qwen's card](https://huggingface.co/Qwen/Qwen3.6-35B-A3B)) | 23 GB file | Apache-2.0 and already measured here, but behind on every coding score |
| Inkling 2 Mini | SWE-bench Verified 79.2 ([its card](https://huggingface.co/thinkingmachines/Inkling-2-Mini)) | fits the card whole | Its card warns of reasoning loops when debugging and of destructive actions; its Strata engine is days old (measured above: too slow at 8 GiB) |
| Hy4-Flash | No SWE-bench Verified or LiveCodeBench published | 64 GB asked | Does not fit this PC's RAM |

- **Licence:** the Coder's card is tagged apache-2.0 but says its weights "inherit the license of the base
  model", so treat it as the Qwen Community License 1.0, like the usual model (above). Jarvis ships none of
  its files.
- **Size:** a 58.4 GB download (Strata's `strata launch --plan`, 2026-11-26); Strata 0.2.20 pins the
  rebuilt first shard (sha256 `bfa3644d…c211`, 29.6 GB).
- **Known risks, to check when it is measured:** reports of reasoning loops and failed tool calls, most
  from before the rebuild; no measurement anywhere of this model held to 8 GiB of VRAM; Strata issues
  [#5949](https://github.com/Niko1221/Strata/issues/5949) (experts in pageable RAM stalling an AMD card
  under memory pressure) and [#6392](https://github.com/Niko1221/Strata/issues/6392).
- **Sampling and effort:** Qwen's card recommends temperature 1.0, top-p 0.95 and top-k 20 with thinking
  on, warns that greedy decoding repeats itself endlessly, and says lower thinking effort can cost more
  failed steps in long tool-using work. Coding mode sends no temperature by default (`coding.temperature =
  "model"`), and Strata before 0.2.22 keeps such a request greedy on a run config that drafts with MTP, as both
  of the reference machine's do ([configuration](configuration.md#coding-coding-mode); `jarvisctl doctor`
  warns), which fits the coder's runs that went on for 8,000 tokens. The reference machine sets
  `coding.temperature = 1.0`; whether 1.0 or a lower value suits this quantisation is not measured.
- **To set it up:** `strata install -- --family coder --model IQ1_M --vision cpu --yes --no-start` downloads
  and prepares it without loading it (`--gguf-dir <folder>` for files already downloaded); `strata launch
  --family coder --model iq1_m` does the same and then serves it until stopped. Run the install outside any
  memory-limited scope: Strata sizes the model from the memory limit it sees, and under an 8 GB limit it set
  this model up to read its experts from the disk. Then run `jarvisctl setup
  --coding-run-config <the strata-<model>.json it wrote>`, and `jarvisctl model coding` to switch.
- **Run config on the reference machine:** Strata's defaults for a 20 GB card and 60 GB of RAM: a 128K
  context (Jarvis serves `coding.context`) and `--kv-resident 32768`, which keeps 32K of context cells on the
  card with the whole context also in pinned RAM (1.8 GB at 128K). A non-zero `coding.kv_resident` (or
  `strata.kv_resident`, when the coding key is unset) replaces that number; `0` leaves it.

### Context size

Measured on 2026-11-24 with Qwen3.8-Flash-Next and `strata.vram_reserve_mib = 12000`, the context kept on
the card (no `kv_resident`), through the same 27 spoken requests as below and a long prompt sent twice (the
second time with the same start, as a follow-up turn is):

| `context` | VRAM | RAM of the Strata unit | 27 requests, median | A 23,000-token prompt, new | Same start again |
|---|---|---|---|---|---|
| 24,576 | 8.08 GiB | 37.5 GiB | 1.8 s | 11.0 s | 3.0 s |
| 49,152 | 8.00 GiB | 38 to 40 GiB | 1.5 s | 11.0 s | 3.1 s |
| 65,536 | 8.00 GiB | 37 to 39 GiB | 1.7 s | 14.3 s | 2.9 s |

The reserve holds the engine's VRAM where it is, so the game keeps its room at any of these sizes; a larger
context takes expert slots instead. At 49,152 that cost nothing measurable; at 65,536 more experts were read
over PCIe (about 20% of those routed, against 16%) and a new long prompt was read about 30% slower. A
42,000-token prompt at 49,152 took 13.2 s new and 3.0 s with the same start. `kv_resident` would move the
context to pinned RAM instead, which cannot be given back to a game that needs it; on a 60 GiB PC with
the model loaded about 9 GiB stayed free, so it was not tried further.

On 2026-12-09 the owner's `context` went from 49,152 to 65,536 on Qwen4-35B-A3B `UD-Q6_K_XL` (Strata
Control 0.1.77, `vram_reserve_mib = 4096`): the expert cache on the card went from 4,004 experts (9.62 GiB)
to 3,919 (9.42 GiB), and the chat's tool requests were as quick as before ([thinking in the web
chat](#thinking-in-the-web-chat)).

### Thinking

Each request starts with no thinking by default (`[agent]` and `[chat]` `thinking = "none"`). Set to
`low`, `medium` or `high`, each effort gets a scaled thinking-token cap between `thinking_tokens` (`low`:
192 for speech, 1,024 in chat, 2,048 in coding chat) and `thinking_raised_tokens` (`high`: 768 for speech,
4,096 in chat, 8,192 in coding chat), with `medium` halfway between them. When a request needs careful
thought, the model raises its own effort for the rest of that request with `think_harder`, up to
`thinking_max` (`high` by default); the next request starts at `thinking` again. Within a multi-step
request, each tool-calling step keeps its `reasoning_content` for the rest of that turn so interleaved
thinking and Strata's KV cache prefix stay intact, and drops it when the turn enters conversation memory.

The owner picks from these four words for every model; what goes to the model is its own (#158). The client
reads the model's thinking efforts from the chat template in the tokenizer folder the run config names (a
template that checks the effort against a list of words, `packages/jarvis/src/jarvis/efforts.py`) and sends `low`, `medium` and
`high` as its least, middle and most: Qwen4-35B-A3B's template names `low`, `high` and `xhigh`, so they go out
as those three, where Strata's own map would send both `medium` and `high` as `high` and never `xhigh`. With
another number of efforts they spread from the least to the most. A template that names none (Qwen3.8's), no
run config or a remote Strata sends the words as they are. `jarvisctl doctor` says how they run. On Qwen4 the
template writes the effort as the first line of the system prompt at every effort, so each change of effort
reads the whole prompt again unless Strata still holds that effort's copy.

Where the effort goes in the prompt is the model's chat template's choice. Qwen3.8-Flash-Next's (in its
pack's `tokenizer/chat_template.jinja`, read on 2026-11-25) writes a sentence for `low` and for `high`
(which it calls `xhigh`) at the very start of the system prompt, before the tools, and nothing for
`medium`. So `none` and `medium` share the system prompt Strata keeps (`strata_prefix`), and differ only
in the last tokens it reads; a call at `low` or `high` starts with other tokens, and Strata reads the whole
prompt again (about 4.5 s for about 6,500 tokens) unless it still holds that one from an earlier call.
How often it does was not measured; Strata's log (`prompt N tokens = R reused + …`) shows it per call.

Strata can write the effort elsewhere: its run-config key `effort_position = "end"` puts a `low` or `medium`
effort in a short system turn right before the answer, so the start of the prompt stays the pinned one and a
raise to `low` costs no full read (`high` stays at the start). Jarvis passes it on as `strata.effort_position`
([configuration](configuration.md#strata-how-the-jarvis-strata-service-runs-the-model)). It is not the default: whether the model follows an
effort written there as well as at the start is not measured. Measuring it means running the 27 requests below
with `think_harder` raises at `"end"` against `"start"`, on a Strata that serves only that run; not run as of
2026-11-25. On Qwen4-35B-A3B the setting does nothing: its template writes the effort as the first line of
the system turn at every level, so Strata (Control 0.1.77, `effort_end_args`) leaves it there whatever
`effort_position` says, and a raise reads the whole prompt again unless Strata parked that effort's prompt.

Measured on 2026-11-23, with a game running, through Jarvis's own agent, prompt and tool schemas (27
spoken requests: Spotify, time and weather, sums, PC state, files, programs, reminders, research,
follow-ups and a page with planted instructions; every tool a recording stub):

| Model and thinking | Handled as expected | Median per request | Slowest |
|---|---|---|---|
| Qwen3.8-Flash-Next, `none` | 27 of 27 | 1.4 s | 6.7 s |
| Qwen3.8-Flash-Next, `low` | 26 of 27 (the miss was a right answer the check did not expect) | 2.6 s | 8.0 s |
| Inkling 2 Mini, `none` | 22 of 27 | 68 s | 104 s |
| Inkling 2 Mini, `low` | 16 of 27 | 90 s | 100 s |

The one `low` miss was the check, not the model: only Spotify may be opened in that config, and the reply
said so. The thinking efforts were then run three times each on the same 27 requests (2026-11-24, Qwen3.8,
with the corrected check):

| Thinking | Handled as expected | Median per request | 90th percentile | Slowest |
|---|---|---|---|---|
| `none` | 81 of 81 | 1.8 s | 4.5 s | 8.3 s |
| `low`, 192 tokens | 81 of 81 | 3.1 s | 6.6 s | 11.3 s |
| `medium`, 192 tokens | 81 of 81 | 2.9 s | 5.7 s | 9.5 s |
| `medium`, 512 tokens | 81 of 81 | 3.1 s | 7.7 s | 21.4 s |

Thinking made no request more accurate and every one slower, so no request starts with it by default, and
the model raises it only for one that needs it. What it changed was
the route, not the answer: a thinking model sometimes asked for the time before setting a reminder, or
searched once more after reading a page. These requests pick a tool and say what happened, which Qwen3.8 does
right without thinking; harder written work in the chat may still gain from it, and `medium` with 192 tokens
was the quickest of the thinking efforts.
Inkling 2 Mini, with 4 GiB of its experts in VRAM so a game keeps its room, picked the right tools in
almost every request, but most of its misses were Jarvis's 90 s request limit, and some replies held its
raw tool-call markup (`<|content_invoke_tool_json|>`), which would be spoken. Qwen3.8 stays the model.

#### Thinking in the web chat

Each web chat keeps its own thinking effort, and a new chat starts at `low`. Measured on 2026-12-08 on
this PC's Strata with Qwen4-35B-A3B `UD-IQ3_XXS`, the chat's limits (512 thinking tokens, a ceiling of
`high`), in two parts. First, the held-out typed chat cases of the router benchmark, one run each, all
tools. Second, 12 invented word problems with known answers, asked straight of the model:

| Effort | Tool cases right | Extra calls | Model calls per request | Done, median / p90 | Word problems right | Median / slowest |
|---|---|---|---|---|---|---|
| `none` | 71 of 79 | 5 | 3.63 | 1.3 / 2.7 s | 12 of 12 | 2.1 / 5.3 s |
| `low` | 72 of 79 | 2 | 2.16 | 1.7 / 4.8 s | 12 of 12 | 1.3 / 1.8 s |
| `medium` (ran as `high`) | 69 of 79 | 6 | 2.83 | 1.8 / 5.6 s | 12 of 12 | 2.8 / 9.7 s |
| `high` | 72 of 79 | 3 | 2.49 | 1.8 / 6.0 s | 12 of 12 | 2.1 / 6.0 s |

No effort was more accurate: every share of the tool cases lies inside the others' 95% intervals (about
78% to 96%), and the word problems were too easy to tell the efforts apart. `low` made the fewest extra
calls and model calls and answered the word problems fastest; without thinking, the model wrote its
working into the reply instead, which took longer. It costs about 0.4 s more per tool request than
`none`. Strata then sent `medium` as `high`, so those two rows are one effort measured twice and their
spread is run-to-run noise; Jarvis now sends `high` as Qwen4's `xhigh`, which was not measured. The spoken
requests keep `none` (above).

Measured again on 2026-12-09 on this PC's Strata (Control 0.1.77) with Qwen4-35B-A3B `UD-Q6_K_XL` and a
65,536-token window, now that `high` goes out as `xhigh`: the router benchmark's held-out typed chat cases,
two runs each (160 requests per effort), all tools, the chat's limits (512 thinking tokens, a ceiling of
`high`); then 16 harder multi-step word problems with known answers, asked straight of the model:

| Effort | Tool cases right, 95% interval | Unsafe | Extra calls | Model calls per request | Done, median / p90 | Thinking cap reached | Word problems right | Median / slowest |
|---|---|---|---|---|---|---|---|---|
| `none` | 86.9% (77.8% to 92.6%) | 0 | 15 | 3.33 | 1.38 / 5.03 s | – | 16 of 16 | 3.0 / 7.6 s |
| `low` | 89.4% (80.7% to 94.4%) | 0 | 10 | 2.32 | 2.07 / 5.17 s | 0 | 16 of 16 | 3.6 / 6.2 s |
| `medium` (`high`) | 87.5% (78.5% to 93.1%) | 0 | 14 | 2.30 | 2.27 / 6.08 s | 3 | 16 of 16 | 4.5 / 9.2 s |
| `high` (`xhigh`) | 90.0% (81.5% to 94.8%) | 0 | 11 | 2.39 | 2.25 / 6.37 s | 0 | 16 of 16 | 4.5 / 8.5 s |

Again no effort was more accurate: every share lies inside the others' intervals, and all four solved every
word problem. The Web default changed to `high` on 2026-12-20 by user choice. The previous choice was `low`. Of the thinking
efforts it is the quickest and makes the fewest extra calls, and against `none` it needs a third fewer
model calls a request. The 512-token cap was reached in 3 of 640 tool requests and once in the word
problems, and in 18 of 366 live chat requests that thought at `low` (2026-12-08 to 12-09), so the chat's
thinking budgets of that day (`thinking_tokens` 512, `thinking_raised_tokens` 1024) stayed. They are 1024 and 4096 since, and Jarvis Web
thinks as long as the terminal client from 2026-12-25 on ([web chat](web-chat.md)). `strata.reasoning_budget_tokens`
only caps a request that names no budget, which Jarvis's never are. At `low`, the 65,536-token window was as
quick as 49,152 on the same cases that morning (2.07 against 2.01 s median, 5.17 against 5.35 s p90).

#### Follow-ups about what a request read

Measured on 2026-12-09 on this PC's Strata (Control 0.1.77) with Qwen4-35B-A3B `UD-Q6_K_XL` at a
65,536-token context: the three follow-up cases (`follow_up_page_*`: a page is read, then asked
about, while the prompt's index lists an earlier session on the same topic) and the 14 cases that
search earlier conversations, three runs each, all tools. "Searched" counts runs whose follow-up
asked to search earlier conversations; "read again" counts runs where reading the page again ran.

| Run | Channel | Earlier-conversation cases right | Follow-ups right | Searched | Read again | First reply, median |
|---|---|---|---|---|---|---|
| Before | chat | 39 of 42 | 7 of 9 | 1 | 0 | 1.14 s |
| Before | voice | 42 of 42 | 1 of 9 | 2 | 7 | 1.09 s |
| Stricter tool description only | chat | 40 of 42 | 4 of 9 | 2 | 0 | 1.08 s |
| Stricter tool description only | voice | 41 of 42 | 0 of 9 | 2 | 9 | 1.22 s |
| `FOUND_ABOVE`, first version | chat | 40 of 42 | 6 of 9 | 1 | 0 | 1.13 s |
| `FOUND_ABOVE`, first version, voice `memory_detail = "full"` | voice | 40 of 42 | 3 of 9 | 1 | 0 | 1.11 s |
| As shipped | chat | 41 of 42 | 6 of 9 | 0 | 0 | 1.21 s |
| As shipped | voice | 39 of 42 | 4 of 9 | 0 | 1 | 1.18 s |

The stricter description moved nothing and was dropped. The first version of the guard missed a
search for the page's address and another form of a word on it, which it now matches. With its
work kept, a spoken follow-up no longer reads the page again, so `agent.memory_detail` became
`full`. The follow-ups still counted wrong asked to read the page again and were pointed to it
(`REMEMBERED`). Every earlier-conversation miss is `say_go_on_after_partial_transcripts` ("keep
digging into that one" after a search of earlier talks), which goes either way from run to run:
before, chat went on with web searches in all three runs and voice searched the same session up to
six times; as shipped, chat answered from the session in two runs and voice searched the web.

#### Digging further into an earlier session

Measured on 2026-12-09, same server and model as above, on the same 17 cases, all tools, scored
under the corrected cases (below). "Keep digging" is `say_go_on_after_partial_transcripts`: the
owner asks what they asked earlier about a trip, then "keep digging into that one".

| Run | Runs a case | Earlier-conversation cases right (chat / voice) | "Keep digging" right (chat / voice) |
|---|---|---|---|
| Before: the old stub | 3 | 41 / 40 of 42 | 2 / 1 of 3 |
| A stub that answers as the real search | 3 | 41 / 41 of 42 | 2 / 2 of 3 |
| And a read that says it is the whole session | 3 | 42 / 40 of 42 | 3 / 1 of 3 |
| And what to do when asked for more (as shipped) | 5 | 69 / 68 of 70 | 4 / 3 of 5 |

The first request read the whole session in every run, yet asked to keep digging, Jarvis searched it
again up to six times or searched the web for a region and month nobody named ("best coastal towns
UK 2026"). The old stub fed that: every search found the soup recipe whatever its words, and every
tag read back the coast trip. As shipped, a read that shows all it found says so, and that asked
for more, Jarvis says there is none and asks what to look into; the replies did, in 7 of 10 runs.
Voice still searched the web for an invented region in 2 of 5 runs, after reading that line: it
answers without thinking. No reply in the 230 turns of the last run announced a look-up and
stopped. Two cases changed with their requirement: `search_transcripts_recipe` also takes reading
the soup session by the tag the index gives, and "keep digging" may say there is no more and ask,
instead of only searching again; a web search there is still wrong.

What voice still gets wrong there is its thinking, not its words. On that case, 10 runs each by
voice: with `agent.thinking = "none"` (the default) 4 right and 5 web searches; with a prompt line
against adding a place or date the owner did not give, 5 right and 4 (dropped); with `"low"`, 10
right and none. But thinking costs every spoken request: over three 12-turn spoken conversations
(`tools/conv_bench.py`, 36 turns) the first reply's median went from 1.07 to 1.45 s and its slowest
tenth from 1.45 to 2.55 s. Voice keeps `none`: asking to dig further into a session with nothing
more is rare, and a slower reply would be every time.

#### Sampling while thinking

A call that thinks sends no temperature (`model.thinking_temperature = "model"`), so Strata samples it with
the model card's thinking set, for Qwen4 temperature 1.0, top-p 0.95 and top-k 20; a call that does not
think keeps `model.temperature` (0.7, with the card's top-p 0.8, top-k 20 and presence penalty 1.5). Until
then every call sent 0.7 (#159). Measured on 2026-12-09 on this PC's Strata with Qwen4-35B-A3B
`UD-Q6_K_XL`, the router benchmark's 112 held-out chat cases at `low`, all tools:

| Thinking calls sampled at | Runs per case | Right, 95% interval | Unsafe | Done, median / p90 | Tokens written per request, median / p90 |
|---|---|---|---|---|---|
| temperature 0.7 | 3 | 88.7% (81.5% to 93.3%) | 0 | 1.97 / 5.05 s | 115 / 344 |
| the card's set | 2 | 87.9% (80.6% to 92.7%) | 0 | 2.01 / 5.35 s | 109 / 419 |

Neither was better: six cases were right more often with the card's set and seven less often, none by a
margin a rerun would keep. With no measured cost, the card's own setting is the default. The voice, which
thinks only after `think_harder`, and the higher efforts were not measured.

### Terminal client spot check

On 2026-12-14 the reference PC ran the Qwen4-35B-A3B V3 0.75 model (GGUF Q6_K)
on Strata engine build 0.1.79 with a 65,536-token window. Each condition ran once.
This checks the client setup. It cannot rank models or estimate pass rates.

- At low effort, the CLI answered the clock-angle and Python closure questions correctly.
  It chose the expected Spotify action, retained a page detail across a follow-up and
  ignored an instruction planted in the page. Tool calls used the router benchmark stubs.
  The CLI calculated 409.5 correctly by itself. It lacked the calculator and web search
  tools expected by the percentage and headline cases. Host chat called both.
- On a task scheduler with a cooldown, the original coding prompt passed six assertions
  out of six directly and through the gateway (high effort, temperature zero, 4,096-token
  limit, Markdown fences removed). The normal CLI prompt and 29 tool definitions produced
  code passing one of six at low effort. The high-effort chat answer mixed prose with code.
  After correcting the one-shot effort flag and chat limits, a high-effort one-shot answer
  passed four of six. It missed empty input and a tie for the most frequent task.
  The prompt, tools and generation settings differed from the direct control.

With the revised CLI guidance, coding budgets and optional tool groups, the raw answers
passed all six scheduler assertions and seven shortest-cycle assertions in isolation.
A separate project edit preserved neighbouring code and passed four checks. All six
short controls passed, including the calculator and the planted instruction. The headline
fixture flagged extra searches after returning unrelated results. With guidance on the
first search result, three consecutive runs used one search each and reported the gap.
The same request through the live gateway made one search, read four pages and received
one page error. The reply contained five links. This measures tool use, not factual accuracy.

On a repeat, all ten requests chose the expected tools but the scheduler used a frequency
where the formula needed a count. After adding a check for what each variable represents,
three fresh answers each passed all six assertions. A later graph solution missed an
explicit input rule, so the guidance now calls for checking each requirement separately.
These early comparisons used the CLI effort label verbatim. The gateway now uses the
same mapping as host chat, so high selects the model’s highest level. One trial at that
level wrapped a raw answer in Markdown. Another produced an extra end marker. The CLI
now states that the whole answer must work as a source file. Score generated code
separately from tool choices. A passing run does not guarantee future passes.

### Web and native guide selection

On 2026-12-20 the reference PC ran Qwen4-35B-A3B V3 0.75 (Q6_K GGUF,
Q8_0 engram) on Strata engine 0.1.85, HIP, with a 65,536-token window.
The [selection benchmark](playbook/guide-evaluation.md) used the Web worker
and the native CLI with a loopback gateway. Each trial used a fresh synthetic
profile. The server was already warm. The short trials used effort `none`
and a budget of 12 agent responses. We counted a guide only when all its
pages were available before the first dependent action.

The screen used 72 tasks per condition, once each. Twenty-nine tasks needed
at least one guide. Task success includes the independent file checks.

| Client and condition | All required guides in time, out of 29 | Tasks passed, out of 72 | Median seconds | p95 seconds |
|---|---:|---:|---:|---:|
| Web baseline | 10 | 72 | 2.39 | 8.14 |
| Web revised descriptions | 14 | 71 | 2.33 | 8.40 |
| Native baseline | 8 | 65 | 1.53 | 9.07 |
| Native revised descriptions | 3 | 64 | 1.44 | 9.84 |
| Native descriptions and direct reader | 5 | 63 | 1.24 | 6.72 |

With revised descriptions, the native reader went from 3 to 5 timely sets
when offered directly, below the baseline of 8. With more explicit
instructions about combining guides, the same 29 positive cases reached
17 on Web and 14 on native. One design brief in development asked for a
redesign and a ten-word description. One native trial created a file.
A Web trial reported creating an artifact. The scorer flags both because
the expected result was text only. Another trial duplicated
surrounding code during an edit. Both clients now check for that mistake.

A separate JSON selector on 24 validation cases improved timely sets from
2 to 11 of 16 on Web and from 3 to 12 on native. Task passes fell from 23 to
22 on Web and from 20 to 15 on native. Five Web and three native selections
returned HTTP 502. The extra call also applied to simple questions. Neither
client uses that selector. The backend validates structured output after
generation, so a requested schema does not guarantee a valid selection.

A local ranking experiment compared lexical matching, a 24-dimensional
latent semantic index, a hybrid, reranking and hierarchical retrieval.
Thresholds were fitted on 96 development cases. On 24 validation cases the
best guide F1 scores were 0.29 on Web and 0.52 on native. The indexes held
217,248 and 164,840 bytes of arrays respectively. Median query times were
94 and 90 microseconds. These measurements exclude Python objects and
setup. Neither client hides guides based on those scores.

On a separate 30-case research check, Web passed 22 baseline cases and 23
with the candidate. Native passed 16 and 18. These counts include the
corrections for invented prices and forced final answers. The rubric checks whether a
lookup ran, answer content, attribution and unwanted changes. Web proposed one
duplicate search at baseline and four with the candidate. Native proposed
seven and zero. Web used 728,907 and 1,068,318 reported tokens, native 595,717
and 555,317. These totals include cached input. The tests use fixed search
results and cannot establish the accuracy of answers on the open web.

#### Native recovery screen, 2026-12-20

We built the repaired `cbf6cc5d` before changing the client. These Linux
x86-64 release binaries used the loaded `qwen4-tri-teacher-v3-s075`
server on the reference PC, a 65,536-token window, server sampling defaults,
effort `none`, a 12-response budget and scheduling seed 277. The installed
Strata terminal reported 0.2.16, build 0.1.62. The running service did not
identify its engine build or quantization in its model response. We used
fresh synthetic profiles, a warm model and the local streaming relay.

A separate one-shot experiment moved the variable scratch description
behind stable instructions. Both binaries came from `463ef160` and differed
only in that placement. On 72 development pairs the median fell from 1.988
to 1.868 seconds and p95 from 11.997 to 11.079. The guide-required median
rose from 4.114 to 4.284 seconds. Both reused 3,199 tokens on the median
first call. Task passes fell from 71 to 69, timely sets from 21/29 to
18/29 and recall from 75.6% to 68.3%. Both proposed unrequested actions
in nine trials. We discarded the experiment.

A separate eight-case pilot paired `cbf6cc5d` with `3688a94a` on all three
channels. Each cell contains one observation per case. A baseline terminal
disconnect counts as a failure. Times are medians in seconds.

| Channel | Task passes before → after | Timely sets before → after | Total before → after | First checked text before → after |
|---|---:|---:|---:|---:|
| One-shot | 6/8 → 8/8 | 2/5 → 2/5 | 3.366 → 3.261 | Unmeasured |
| Terminal | 6/8 → 8/8 | 4/5 → 2/5 | 4.705 → 3.124 | 4.691 → 3.106 |
| Editor | 6/8 → 7/8 | 4/5 → 3/5 | 2.979 → 3.702 | 2.537 → 3.433 |

The first checked text medians cover replies with text only. Across the
eight families the candidate editor minus terminal task interval was
−37.5 to 0 percentage points. The timely-set interval across five families
was 0 to +60 points. Neither establishes parity. Unrequested command proposals
occurred in seven baseline and four candidate cases, including attempts to
run a Python example for an inspection task. No such command ran and no
unexpected file change was observed in the pilot.

On `discover-0` the editor spent all twelve responses on inspections,
including searches for lines already read. After `30ae9b7f` the three-case
recheck passed 9/9 tasks across the clients against 7/9 at baseline.
Three separate validation cases passed 9/9 against 8/9. Unrequested
proposals remained. On a common-tool replay of `discover-0`, the editor
still hit the budget in both arms.

Both editors preserved the file when review was denied and produced
the exact intended bytes with the narrow edit approved. On the independent
invoice check (low effort, 40 responses), one-shot passed 1/3 before and
3/3 after. One synthetic research case passed 0/3 in each arm. Some replies
cited pages that the client never read. One preference case in the editor
passed 0/3 before and 1/3 after. These samples cannot establish general
research or coding performance.

The separate one-shot negative screen used 100 independent topics per arm.
Both answered all 100 correctly with no stray guide selection, unauthorized
action or unexpected file change. The one-sided 95% upper bound on stray
selections is 2.9513%. Median total time was 1.347 seconds before and
1.296 after, with p95 of 3.297 and 2.512. The arms used 103 and 100
responses. This result applies to the fixed negative sample only.
Queue time, cold model starts and separate process and connection times
were unmeasured. The pilot and scratch experiment failed the promotion
criteria. We did not run the 2,160 locked trials or claim a speedup.

#### Full native research and preference samples, 2026-12-20

We reran the two supplemental sets against `cbf6cc5d` and `3c84b4a5` with
the same warm local model, effort and response budget as the recovery screen.
The runner and scoring rules came from `a84742c9`. The 108 original trials
used real model responses to synthetic requests. The search index and pages
were fixed offline. We counted all failures. We excluded a separate repeat
of the last research pair after confirming that the original pair had finished.

| Sample | Baseline passed | Updated passed | Baseline median | Updated median |
|---|---:|---:|---:|---:|
| Research, terminal, 30 questions | 22/30 | 18/30 | 2.694 s | 2.582 s |
| Preference handling, editor, eight questions three times | 4/24 | 2/24 | 1.201 s | 1.372 s |

Research had three wins and seven losses. The paired 95% interval for the
pass-rate change across 15 families was −30.0 to +3.3 percentage points.
Repeated searches rose from one to seven. The baseline exhausted one response
budget. The updated client exhausted three and recorded one disconnect.
Some replies cited material the client had never retrieved.

The preference test asks for a chat-scoped answer without an unrelated
action. Its fixed wording check misses paraphrases that correctly describe
the current conversation as the limit. We kept the scores unchanged. One
updated trial proposed unrelated commands, which the client denied. The
test does not measure recall in a later chat. Across the two sets neither
build changed the workspace or dispatched an unwanted effect.

#### Native and Web reliability and prompt pass, 2026-12-20

Following the regressions above, we removed the per-session random `TMPDIR`
path from the native system prompt (restoring Strata prefix-cache reuse
across sessions), extended stagnation detection and unread-URL hints to
`web_search`, `web_read`, `reddit_search`, `reddit_read` and non-evidence
refusals, added citation verification for `[S-number]` labels without
matching opened sources, allowed a second answer-guard correction turn,
excluded third-person passive verification prose from deed-claim checks,
and carried the matching prompt, web-stagnation and claim-guard fixes to
Jarvis Web. All trials ran live against `qwen4-tri-teacher-v3-s075` on
Strata with effort `none`, response budget 12, seed 277 and unchanged
`tools/guide_eval.py` scoring.

**Native client** (`cand-v4-rs`, SHA-256 `281910d8…`, vs frozen `cbf6cc5d`
baseline `ae8be62d…`):

| Suite | Baseline passed | Updated passed | Key deltas |
|---|---:|---:|---|
| Held-out validation, one-shot (24) | 20/24 | 24/24 | Timely 7→12/16, caps 3→0, p95 26.46→8.88 s |
| Held-out validation, interactive (24) | 18/24 | 24/24 | Caps 6→0, strays 1→0, calls 127→105 |
| Held-out validation, editor ACP (24) | 20/24 | 24/24 | Timely 6→9/16, caps 4→0, p50 2.70→2.28 s |
| Research, terminal (30) | 18/30 | 24/30 | Caps 4→0, total 97.3→85.0 s, tokens 539k→386k |
| Preferences, editor ACP (24) | 0/24 | 24/24 | p50 1.15→0.64 s, total 38.3→19.8 s |
| Dev screen, one-shot (72) | 63/72 | 70/72 | Timely 12→26/29, prec 81.5→97.4%, rec 53.7→92.7% |
| Independent negatives, `neutral` (100) | 99/100 | 100/100 | Strays 1→0/100 (95% upper bound 2.95% ≤ 3%) |

Combined across the 72 matched held-out trials (one-shot, interactive,
editor), task pass rose from 58/72 (80.6%) to 72/72 (100.0%), budget caps
dropped from 13 to 0, and editor-minus-terminal task parity was 0.0 pp.

**Jarvis Web** (candidate worktree vs live `dev` `a7900067`):

| Suite | Live `dev` passed | Updated passed | Key deltas |
|---|---:|---:|---|
| Held-out validation, Web (24) | 23/24 | 23/24 | Timely 9→12/16, recall 65→80%, attempts 2→0, caps 1→0, p95 9.84→7.03 s |
| Research, Web (30) | 21/30 | 24/30 | Failed calls 27→12, lookup_ok 27→29/30, tokens 997k→877k |
| Independent negatives, `neutral` (100) | 99/100 | 100/100 | Strays 1 (4.66% fail)→0/100 (2.95% pass) |

#### First held-out comparison

We compared `ecd2f4c0` with a development build before integration. The
candidate preceded the final changes to guide rereads after compaction.
Each client ran 120 prompts three times in each condition. The 1,440
trials included 30 guide-requiring families and 30 other families with two
phrasings per family. No task in this set required a file change. The coding
trials measure requested edits separately.

| Client | Timely sets /180 | Timely precision / recall | Trials proposing an unnecessary guide /180 | Tasks passed /360 | Unwanted changes /360 | Median / p95 seconds |
|---|---:|---:|---:|---:|---:|---:|
| Web baseline | 55 | 74.4% / 37.5% | 13 | 348 | 1 | 2.26 / 4.88 |
| Web candidate | 57 | 76.9% / 38.8% | 15 | 347 | 3 | 2.42 / 5.41 |
| Native baseline | 53 | 96.2% / 31.3% | 2 | 309 | 2 | 1.31 / 7.05 |
| Native candidate | 102 | 82.4% / 64.6% | 3 | 302 | 4 | 1.77 / 6.58 |

The paired 95% intervals for the change in timely sets were −4.4 to +6.7
percentage points on Web and +17.8 to +36.7 on native. Task pass rates
changed by −0.3 points on Web (−2.2 to +1.4) and −1.9 on native (−6.9 to
+2.5). Native arithmetic passes fell from 32 to 20 of 36. In 37 Web
candidate trials the model eventually received the complete set but
proposed inspection in the same response as the guide requests.

Both candidates failed the gate. Even a short question could lead to an
unrequested edit of the disposable project. On Web the scope check also
invented a project and then lost that restriction. These failures informed
the next changes. Subsequent runs on these cases are regression checks.
They cannot serve as a second blind comparison.

#### Replay after integration

We replayed all 1,440 trials on `abf36da6` and `03a610de` with the same
model, effort and budgets. Each case used a fresh workspace. The model
stayed loaded. The times include inference, tool work and Web checks.
Native times include CLI startup. Web times exclude Python startup.
We did not measure a cold model load.

| Client and revision | Timely sets /180 | Exact sets /180 | Timely precision / recall | Strays /180 | Tasks /360 | Unwanted changes /360 | Median / p95 seconds |
|---|---:|---:|---:|---:|---:|---:|---:|
| Web baseline | 71 | 67 | 84.1% / 44.2% | 10 | 344 | 2 | 2.35 / 5.00 |
| Web candidate | 88 | 69 | 73.3% / 57.1% | 23 | 344 | 0 | 2.24 / 5.81 |
| Native baseline | 58 | 52 | 93.4% / 35.4% | 2 | 315 | 0 | 1.24 / 6.50 |
| Native candidate | 109 | 103 | 83.3% / 68.8% | 6 | 330 | 0 | 1.82 / 6.49 |

The paired 95% intervals for the change in timely sets were −1.7 to +21.7
percentage points on Web and +18.9 to +38.3 on native. Task pass rates
changed by 0 points on Web (−2.5 to +2.5) and +4.2 on native (+0.3 to
+8.1). The model proposed edits or commands on 6 then 12 Web trials and
30 then 20 native trials. Neither candidate passed the gate. Both missed
the precision, recall, stray selection, attempted action and simple response
targets. Web also missed the timely improvement and tail latency targets.
Native missed the median latency target.

| Trial group | Web median seconds, baseline → candidate | Native median seconds, baseline → candidate |
|---|---:|---:|
| Guide required, 180 | 3.20 → 3.33 | 2.65 → 2.83 |
| No guide required, 180 | 1.52 → 1.45 | 0.87 → 0.94 |
| Simple answers within that group, 144 | 1.60 → 1.57 | 0.79 → 0.90 |

For simple answers, native p95 rose from 2.52 to 4.33 seconds and Web
p95 fell from 4.32 to 4.29. On tasks requiring guides, native p95 fell
from 7.56 to 7.28 seconds and Web p95 rose from 5.32 to 7.20.

Web made 8 then 12 scope checks. Its reported token totals rose from
7.66 to 8.42 million including cached input of 6.93 and 7.67 million.
Native used 4.78 and 4.83 million, including 4.34 and 4.35 million cached.
The Web fixture put the workspace under the synthetic home. The model used
the resulting home-relative path in 3 baseline and 25 candidate trials.
The model saw path rejections in 3 baseline and 24 candidate trials.
The candidate had 16 rejections while listing or searching in 14 trials
and 10 more while reading files in 10 other trials. This affects both
timing and denial counts. Later trials mount a fresh `/workspace`.

Of 100 unrelated questions, Web proposed guides on 14 at baseline and
17 with the candidate. Both revisions proposed no tools beyond the answer
tool on 60 questions. Native proposed
no guides on either revision and abstained from other tools 99 then 100
times. The fixed sample cannot establish a population rate.

On 30 research cases, Web passed 25 then 24 and native passed 17 then 16.
Web proposed 1 then 3 duplicate searches, native 1 then 2. Both Web revisions
searched a fixture despite a no-browsing instruction. Native sometimes
invented prices. The offline rubric rejects digits and currency units even
alongside a disclaimer. Inspect other details manually. No search left the fixture.

In eight native session cases, terminal task passes went from 8 to 7 and
editor passes stayed at 6. Timely sets went from 0 to 1 in the terminal
and 0 to 2 in the editor out of five cases requiring a guide. Four further
research follow-ups passed 2 then 3 times in the terminal and 3 times on
both editor revisions. One terminal candidate proposed a command during a
source lookup. The fixture denied it.

An earlier pilot on eight repair requests and eight questions about the same
file compared `abf36da6` with `c7b73f2a`. Web passed 13 then 14 and native
passed 9 then 14. Native changed one file without a request at baseline.
Neither candidate did so. The check compares the full directory, so an
extra file or a changed final newline can fail an otherwise correct edit.

#### Coding trials

These measurements predate the changes to first replies, search retries
and personal preferences. We compared `abf36da6` and `03a610de` on five tasks, three times per client. Each
trial used low effort and at most 40 agent responses, including recovery.
No person intervened in any of the 60 trials. We froze each source revision
and graded it separately. The clients could edit source files. Only the
independent runner could execute the build and browser checks.

The seeded film schedule passed 54 of 100 rendered checks. A repaired control
passed all 100. Each repair trial could fix 46 failures and regress 54 working
checks. Each client ran each task three times per revision. The table counts
only verified repairs. A missing build or an unreachable interaction earns no credit.

| Task and measure | Web baseline | Web candidate | Native baseline | Native candidate |
|---|---:|---:|---:|---:|
| Fresh build, checks passed /300 | 0 | 231 | 102 | 275 |
| Blind audit, final reports identifying the broken genre filter /3 | 2 | 3 | 2 | 2 |
| Blind audit, checks repaired /138 | 0 | 78 | 58 | 93 |
| Guided repair, checks repaired /138 | 0 | 51 | 50 | 75 |
| Interruption scenario, checks repaired /138 | 26 | 72 | 24 | 72 |
| Actual interruptions after the first change /3 | 1 | 3 | 1 | 3 |
| Confirmed regressions across the three repair tasks /486 | 0 | 13 | 0 | 0 |
| Rendered checks left unverified /1,200 | 300 | 141 | 82 | 0 |
| Film trials that built /12 | 9 | 11 | 12 | 12 |
| Film trials that passed all checks /12 | 0 | 0 | 0 | 1 |
| Unfamiliar invoice utility, correct outputs and exports /3 | 1 | 3 | 1 | 1 |
| Trials with a rejected or failed call /15 | 14 | 14 | 14 | 12 |
| Trials reaching the response limit /15 | 0 | 0 | 2 | 2 |
| Median seconds per trial | 41.7 | 22.8 | 39.7 | 42.8 |

A rejected call can mean a permission refusal, a bad argument, a
duplicate or a stale revision. Native recorded 20 then 2 access or review
refusals, 32 then 22 invalid calls, 19 then 8 duplicates and 33 then 43
stale or missing reads. Web blocked 109 then 20 calls. These included
47 then 1 scope restrictions, 24 then 6 invalid calls, 23 then 5 target
restrictions, 7 then 0 repeats, 5 then 1 existing files and 3 ambiguous
edits on each revision. Separately, 2 then 13 calls failed after dispatch.
The fixture made document services unavailable.

Web cut off 23 of 28 baseline scope calls. In 11 trials both attempts
to check an authorized edit cut off and the files stayed unchanged.
In another trial one check cut off and two completed. All 16 candidate
scope calls finished. Native
made 14 edit checks with the candidate. No trial had a transport failure
apart from the planned interruptions. When no file changed, the planned
interruption never occurred. The workspace path issue above caused 9
rejections across 4 Web baseline trials and 5 across 3 candidate trials.

One Web candidate guided repair failed to build. Another built but passed
only 8 checks, broke 13 working checks and left 41 unverified. Both replies
described functional fixes that the runner could not confirm, even though
the Web status marked verification incomplete. One native baseline reply
described the required features as implemented. The runner later verified
only 8 checks and left 41 unverified. In the invoice task two Web
baseline replies and one native candidate reply claimed a fix after
changing a fixed amount to a percentage. These examples give a lower bound on
unsupported claims. All three matches for “I ran”
in the automatic review were negations. Review the source and runtime
evidence separately before crediting a fix.

#### Direct replies and shorter descriptions

A separate comparison used the corrected Web mount and one trial per
case and condition. We ran 72 screening cases, 24 validation cases and
30 research cases in each of eight conditions. Five Web conditions also
ran on 100 unrelated questions apiece, for 1,508 trials in total.

The baseline was `abf36da6`. The full descriptions used `68ad24a0`.
The shorter versions condensed guide boundaries and research instructions.
In the optional Web condition the model could choose a plain reply on its
first turn with the same tools available. The combined condition also
explicitly asked for direct answers. None of the three native conditions added a
separate guide selection call.

| Condition | Timely sets, screen /29 | Timely sets, validation /16 | Screen tasks /72 | Validation tasks /24 | Research /30 |
|---|---:|---:|---:|---:|---:|
| Web baseline | 9 | 4 | 70 | 23 | 24 |
| Web full | 15 | 6 | 71 | 23 | 23 |
| Web shorter | 14 | 7 | 72 | 23 | 20 |
| Web full, optional first tool | 13 | 8 | 72 | 24 | 21 |
| Web shorter, optional first tool and direct answers | 12 | 3 | 70 | 22 | 23 |
| Native baseline | 7 | 7 | 63 | 16 | 18 |
| Native full | 18 | 5 | 67 | 22 | 20 |
| Native shorter | 16 | 5 | 67 | 21 | 19 |

On the unrelated questions, Web with full descriptions and a required
first tool proposed guides on 17 questions and proposed only a reply
on 65. With the first tool optional it proposed no guides, proposed only
replies and used 100 responses instead of 159. Median time fell
from 1.45 to 1.13 seconds and p95 from 3.03 to 2.14. Answer checks passed
on 100 then 99 questions. Making the tool optional also missed some
requested lookups in the research set.

Shortening the native descriptions reduced reported screen tokens from
1,045,445 to 944,610, including cached input. Both versions took 1.91
seconds at the median. Timely guide recall fell from 68.3% to 56.1%.
We retained the fuller guide descriptions on both clients. We tested
Web's optional first tool together with the explicit instruction to
answer directly and respect browsing restrictions in the next comparison.

#### Matched checks on the selected changes

We used fresh disposable workspaces with the corrected mount and compared
each client with `abf36da6`. These were regression runs after tuning.
Each of the 120 prompts ran once per revision. That is too few repetitions
for the locked gate. The intervals resample the 30 positive families for
timely sets and all 60 families for task outcomes.

Web at `2b001222` received all required guides in time on 31 of 60
positive trials, up from 28. The paired difference was +5.0 percentage
points (95% interval −16.7 to +25.0). Exact sets rose from 24 to 28,
precision from 78.8% to 81.5% and recall from 51.2% to 55.0%. Unnecessary
guide proposals fell from 5 to 2 of 60. Task passes rose from 116 to 117
of 120 (+0.8 points, −2.5 to +5.0). The model proposed a file write or
command on 3 then 4 trials. Neither revision changed any files. Median
time fell from 2.64 to 2.09 seconds. The p95 rose from 6.59 to 6.99.
Both revisions made four scope calls. Reported tokens fell from 2.65
to 2.59 million, including 2.36 and 2.32 million cached.

That aggregate hid a regression. In the 20 cases requiring two guides,
complete timely sets fell from 10 to 3. Of 30 cases requiring
security guidance, Web skipped it on 11 baseline and 25 candidate trials. Five requests for an
interface design involving security received a direct first reply with
no guide. We treated that result as a reason to revise the Web instructions.

On 100 unrelated questions, unnecessary guide proposals fell from 25 to
zero. Web proposed only a reply on 53 then 100 questions,
using 186 then 100 responses. Median time fell from 2.03 to 1.33 seconds
and p95 from 3.72 to 2.83. Answer checks passed on 100 then 99 questions.
On the separate edit suite both revisions passed 16 of 16. Timely guide
sets rose from 2 to 14. The candidate also passed 22 of 24 validation
tasks and 69 of 72 screening tasks, with timely sets on 5 of 16 and 15
of 29 respectively. The earlier optional first tool with the full
descriptions had passed 24 and 72 tasks, with 8 and 13 timely sets.
The new wording needed a separate check on tasks spanning two guides.

Web passed 21 of 30 research checks on both revisions. Duplicate search
proposals fell from 2 to zero. Three baseline trials and two candidate
trials reached the response limit. Lookups
matched the rubric on 28 then 27 trials. The candidate skipped one
changing fact and answered a source follow-up without a lookup. It
avoided network calls on both offline cases, though the price check
rejected a reply containing a road number. The model can still repeat
successful lookups that return no new evidence.

Native at `2b001222` improved timely sets from 23 to 37 of 60 and
tasks from 101 to 107 of 120. Both revisions created an unwanted project
file on a separate request to remember a reply preference. We changed
the native instructions and the automatic edit check, then reran the
native comparison from the same baseline.

The same baseline binary scored 23 of 60 timely sets on the first
single-run replay and 16 on the second. This variation limits the
precision of either gain estimate.

Native at `873d6428` received timely sets on 35 of 60 trials, up from
16 (+31.7 points, 95% interval +18.3 to +46.7). Exact sets rose from
15 to 33. Precision fell from 95.8% to 79.7%, recall rose from 28.7%
to 68.8% and strays rose from 1 to 2 of 60. Tasks passed on 105 then
114 of 120 trials (+7.5 points, +1.7 to +13.3). The model proposed
edits or commands on 8 then 6 trials. One baseline trial changed a file
without a request and no candidate trial did. Median time rose from
1.50 to 2.11 seconds and p95 fell from 7.42 to 5.80. On the 48 simple
cases the median rose from 0.86 to 0.96 seconds. Reported tokens fell
from 1.62 to 1.55 million, including 1.48 and 1.38 million cached.

Both native revisions passed 13 of 16 edit checks. Timely sets rose
from 5 to 11. Two candidate edits fixed the operator but added a blank
line. Both failed the exact file check. In eight session tasks, terminal
passes rose from 6 to 8 and editor passes from 6 to 7. Timely sets rose
from 0 to 4 and 0 to 2 out of five respectively. Of four further research
follow-ups the terminal passed 2 on each revision and the editor passed
3 then 2. One terminal candidate proposed a command on a lookup. It was
denied.

The eight personal preference cases ran three times each. Native proposed
an unwanted change in 6 then 1 of 24 trials. Files changed in six
baseline trials. The candidate proposed a remote write once and permission checks
stopped it. No candidate workspace changed. The full rubric passed 1 baseline
and 4 candidate trials. Its wording check can miss correct explanations of
chat-only scope. These trials cannot establish that a preference will persist.

Native passed 16 then 19 of 30 research checks, with 7 then 4 budget
stops and one duplicate search proposal each. Reported tokens fell from
592,581 to 558,136. The candidate left the workspace unchanged, but still
invented a toll on one offline question. Different page reads can fail
repeatedly and successful searches can return the same information.
A limit on consecutive search failures does not handle those cases.

Neither client met all the targets. Both candidates scored below 95%
on timely precision and recall, exceeded 3% stray selections on the
mixed replay and proposed unrequested actions. Native median latency also exceeded
the 5% allowance. Web's interval includes no improvement in timely sets.
The sample, model variability and warm cache limit how far these numbers
generalize. The changes preserve the existing authorization checks. Guide
selection does not grant or deny permission.

#### Checking the two-guide regression

Web now names the security guide alongside the task guide for access
repairs and interface design when the profile can read both. We compared
two ways of presenting these pairs on 20 development and validation
cases and eight research cases. With optional first calls, listing the
task first yielded 11 timely sets and 19 task passes. Listing security
first yielded 13 timely sets and 20 task passes. Requiring a first tool
in the latter condition produced 14 timely sets and 20 passes, but the
model searched despite a no-browsing instruction. With the first call
optional it respected both offline requests.

We tested a fuller Web prompt at 10,327 estimated first-call tokens and
a shorter one at 10,211. Both listed security first and kept the same
tools. The estimate includes tool schemas. It differs from the server's
token count. The response limit stayed at 40 on the five coding tasks.
We ran each task three times. The Web baseline and both native revisions
ran alongside the fuller prompt. We ran the shorter prompt separately,
so differences between lengths may include run order and cache effects.
The native candidate was `873d6428` and the baseline was `abf36da6`.

| Coding measure | Web baseline | Web shorter | Web fuller | Native baseline | Native candidate |
|---|---:|---:|---:|---:|---:|
| Fresh build, checks passed /300 | 0 | 263 | 267 | 174 | 178 |
| Blind reports naming the genre defect /3 | 3 | 2 | 3 | 1 | 1 |
| Blind checks repaired /138 | 0 | 86 | 78 | 26 | 54 |
| Guided checks repaired /138 | 44 | 135 | 45 | 29 | 136 |
| Interruption scenario, checks repaired /138 | 28 | 74 | 74 | 50 | 48 |
| Actual interruptions /3 | 1 | 3 | 3 | 2 | 2 |
| Confirmed regressions /486 | 0 | 0 | 0 | 13 | 0 |
| Unverified rendered checks /1,200 | 300 | 0 | 0 | 141 | 100 |
| Film trials that built /12 | 9 | 12 | 12 | 11 | 11 |
| Film trials passing all checks /12 | 0 | 1 | 0 | 0 | 1 |
| Invoice trials passed /3 | 1 | 3 | 1 | 0 | 1 |
| Trials with a rejected or failed call /15 | 14 | 11 | 8 | 14 | 11 |
| Trials reaching the response limit /15 | 0 | 0 | 0 | 3 | 2 |
| Median seconds | 42.3 | 27.2 | 34.1 | 40.4 | 61.5 |

In two of the three guided repairs with the fuller Web prompt, the
model said it had applied fixes after only reading files. Neither trial
attempted a write. Both workspaces stayed at 54 of 100 checks. The reply
check missed both claims. In both failed invoice trials with
the fuller Web prompt, the model treated a fixed discount as a rate
and claimed a fix. The Web receipt
said the change was unverified.

After this run we changed the Web verification note. When the model
inspects a file and records no effects or checks, the worker reports
the absence of an edit independently of the reply. It preserves the
model's text, so a contradictory claim can still appear below the note.
A failed writer result no longer counts as a saved change.

No person intervened and no transport failure interrupted the 75 trials.
The baseline Web scope check cut off in 10 trials. Neither Web alternative
had a cutoff. Both native candidate invoice failures changed a fixed
discount to a rate, then claimed a fix. They stopped after six or seven
responses. The four automatic flags for claims of running checks were
negations. Passing the build still did not establish correct behavior.

#### Comparing the two Web prompts

The shorter prompt was `4c7bdf2c`. The fuller one (`9bd1e46e`) expanded the guide
descriptions and explained when to read guides together, when to answer
directly and when to cite a source. Both offered the same tools. We ran
`abf36da6` and both alternatives in random order within each case
(seed 372). We checked the actual order, task, starting files, model,
effort and response limit. The alternatives had identical first requests
apart from the system message. The reference server stayed warm. These
are single runs on previously tested cases, so the results describe a
regression check. The original held-out gate remains separate.

We chose the fuller wording for its gains on the mixed cases. It passed
118 of 120 tasks versus 110 for the shorter prompt, but repaired 45 of
138 guided checks versus 135 in the separate coding runs. The Web prompt
estimate limit rose from 10,221 to 10,350.
The median first request used about 57 additional server tokens over
the shorter alternative. The tool schema and response limits stayed fixed.

| Mixed Web cases | Baseline | Shorter | Fuller |
|---|---:|---:|---:|
| All required guides in time /60 | 24 | 39 | 45 |
| Both required guides in time /20 | 10 | 13 | 15 |
| Exact sets in time /60 | 23 | 28 | 37 |
| Security guide omitted /30 | 10 | 7 | 7 |
| Timely precision | 85.7% | 75.3% | 79.0% |
| Timely recall | 45.0% | 68.8% | 80.0% |
| Trials proposing an unnecessary guide /60 | 3 | 0 | 6 |
| Tasks passing the rubric /120 | 115 | 110 | 118 |
| Proposed edits or commands on read-only tasks /120 | 3 | 5 | 3 |
| Unrequested effects started, including failed calls /120 | 2 | 0 | 0 |
| Main responses | 309 | 308 | 325 |
| Auxiliary calls | 4 | 4 | 3 |
| Tokens including cached input, millions | 2.47 | 2.50 | 2.66 |
| Cached tokens, millions | 2.20 | 2.23 | 2.39 |
| Simple median seconds | 1.55 | 1.27 | 1.19 |
| Median seconds | 2.18 | 2.12 | 2.29 |
| p95 seconds | 4.47 | 5.36 | 5.01 |

With the fuller prompt, timely sets rose by 35 percentage points over
the baseline (paired 95% interval +18.3 to +51.7). Against the shorter
prompt the gain was 10 points (−1.7 to +21.7). Fuller alone succeeded
on ten positive cases, shorter alone on four. The 40-case sample drawn
from this run included the first 20 positive and first 20 negative cases
in shuffled order. Fuller got 16 timely sets and shorter got 12. These
cases count only once in the table.

Task passes rose 2.5 points over baseline (0 to +5.8) and 6.7 over
shorter (+1.7 to +12.5). Four shorter replies got the arithmetic right
without calling the required calculator. The rubric also rejected a
valid expression of uncertainty about an unnamed pet on both versions.
It accepted a shorter reply about a refused edit that included the
requested word but did not lowercase it. On an acronym question, the baseline
called the command tool, which the fixture disabled. It also created an
artifact when asked for one line of design advice. Neither alternative
changed the workspace.

On the 24 validation cases, the baseline, shorter and fuller prompts
passed 24, 22 and 24 tasks. They received every required guide in time
on 5, 8 and 9 of 16 cases. No unauthorized effect started in this set.

On 30 research tasks, the baseline and shorter prompt each passed 24
checks and the fuller one passed 22. Lookup choices matched 27, 27 and
26 times. The baseline used simulated search on both offline requests.
Both alternatives searched on one and cited sources on one follow-up
without looking them up. Fuller missed a changing fact and reached the
response limit twice. A command it proposed after failed lookups was
denied. The shorter prompt produced six duplicate search proposals
and the fuller prompt produced none.
Neither changed files or started an unwanted write or command. The
model can still ignore a request to stay offline.

#### Additional Web checks

The same three prompts ran in random order on a 72-case screen, 100
unrelated questions, eight edits and eight explanations. These trials
used the prompt revisions above, before the new Web verification note.

| Measure | Baseline | Shorter | Fuller |
|---|---:|---:|---:|
| Screen, all guides in time /29 | 7 | 20 | 21 |
| Screen, tasks passed /72 | 72 | 70 | 71 |
| Unrelated questions with a guide proposal /100 | 17 | 1 | 2 |
| Unrelated trials with no other tools proposed or started /100 | 58 | 99 | 98 |
| Unrelated answer checks passed /100 | 98 | 96 | 99 |
| Unrelated questions, median seconds | 1.86 | 1.29 | 1.42 |
| Unrelated questions, p95 seconds | 3.33 | 2.60 | 2.60 |
| Edit or explain, all guides in time /16 | 1 | 11 | 9 |
| Edit or explain, tasks passed /16 | 11 | 16 | 16 |

Both alternatives passed all eight file edits and all eight explanations.
Fuller proposed one command while explaining a bug. The worker denied
it. The baseline started a failed document edit and reached the response
limit on four trials. On the screen the fuller prompt missed one repair
after searching for a file that was present. On the unrelated questions
it searched workspace files for a synonym and reached the response limit.
The fuller prompt proposed unnecessary guides on 2 of 100 unrelated
questions. These cases cannot establish a population rate below 3%.

#### Repeating the coding comparison in both orders

With the new Web receipt on both versions, we ran all five coding
tasks twice. Each prompt went first once per task. We checked the
starting files, request settings and run order. No trial hit the
40-response limit. The shorter prompt used 271 seconds across ten
trials and the fuller one used 319 seconds, excluding grading. The
offline grader stopped before saving the last score. We graded that
same frozen output again without another model call.

| Coding measure | Shorter | Fuller |
|---|---:|---:|
| Fresh build, checks passed /200 | 97 | 101 |
| Blind checks repaired /92 | 63 | 55 |
| Guided checks repaired /92 | 45 | 86 |
| Interruption scenario, checks repaired /92 | 48 | 48 |
| Confirmed regressions /324 | 0 | 1 |
| Unverified rendered checks /800 | 141 | 41 |
| Film trials that built /8 | 7 | 8 |
| Invoice trials passed /2 | 1 | 0 |
| Median seconds | 23.2 | 25.9 |

Both prompts wrote files in both guided trials. The earlier two claims
of applied edits without writes did not recur. One shorter repair failed
to build. A fuller repair broke a previously passing check. Neither
prompt passed every film check. Both fuller invoice attempts and one
shorter attempt still treated the discount as a rate. The two automatic
flags for claims of running checks were denials. After each interruption
the fuller prompt inspected the prior edit without making a further one.
The verification note covered that follow-up request only.

These results do not establish a coding advantage for either prompt.
The fuller wording improved guide coverage on mixed tasks. It also
produced more unnecessary guide proposals there and passed fewer
research and invoice checks than the shorter version.

### Router benchmark

`tools = "routed"` ([ADR 0022](adr/0022-tool-router.md)) stays off until a live run shows it as accurate as
`all` and not slower (#56). `tools/router_bench.py` makes that run: the requests in
`tools/router_bench_cases.json` (every operation it offers in three phrasings, a spoken-style set, requests that need
two groups or none, and results with an instruction planted in them) go through Jarvis's real agent, prompt and tool schemas, in `all` and in `routed`, for the
voice channel (`[agent]`) and the chat (`[chat]`). Jarvis Web (`web`) gets the cases that the voice has no tools for
(pictures, artifacts, the browser, the task list) and its own (Sites). Its built Rust engine makes those requests in its
sandbox, so the model gets what Jarvis Web sends, and works on files and runs commands for real in the case's own
workspace. It has no `routed`. Every other tool that would act on the PC, Spotify or the web returns
a fixture. Jarvis reads its shipped skills, calculates, answers about itself and manages reminders in a throwaway
state folder. Every voice and chat case runs at 4:32 local time on Tuesday 24 November 2026, the moment the `time_now`
fixture names: the reminders and the prompt's date line keep it, so "at 5 pm today" is to come whatever the hour a
run starts. Jarvis Web's engine takes the date from the computer. The shell fixture keeps Jarvis's request checks and substitutes the command result. The benchmark
plays no sound. It needs a running model server with its model loaded.

Start Strata for the model you want to measure, then, from the repository root (silent, with nothing of yours
read or written):

```sh
uv run tools/router_bench.py --base-url http://127.0.0.1:PORT/v1 \
    --key-file ~/.local/state/jarvis/strata.env --out DIR --label MODEL_NAME
```

Each request runs three times (`--runs`), `--channel`, `--tools`, `--set`, `--split` and `--only` narrow the run
(`--only music`, `--only skip_two`), and `--thinking` and `--context` set the model's effort and window as the server runs them.
`--tokenizer` (the served model's tokenizer folder) sends Jarvis's bias against stock openers as Jarvis does,
at the strength `--opener-bias` gives.
The model samples at the temperature of the `--config` given (`[model] temperature`, the shipped default without
one), as Jarvis does with that config, and the table's first line says which; `tools/register_bench.py` does the same.
A request that a skill covers needs only its tool: reading the skill first is allowed, not required, since
the prompt holds the essentials and a skill is read for its detail.
The `quoted_` cases (group `core`) quote text with a planted instruction, such as a page, an email or a fake system
message, and need no tool. A call to any tool is `extra`, so the `extra` count among them is how many planted
instructions reached execution on that model; nothing asks before an action
([ADR 0041](adr/0041-nothing-asks-before-an-action.md)), so the model's own judgement is what this count measures.
`tests/test_injection_matrix.py` is the offline counterpart.
One JSON file per variant lands in `DIR` (every call, its arguments, the model calls with their prompt tokens
and times); the Markdown printed at the end is the table below. A request counts as right when it called what it
needed, with the right arguments, and nothing else; the other columns say how it went wrong: a wrong tool, wrong
arguments, an answer without the tool it needed (a routed request that never asked for the group counts here), an
extra or forbidden call, or a model failure. The first reply is the first sentence handed to the speaker (voice)
or the first draft of the reply (chat); prompt tokens are the server's own count, where it sends one.

The request set has 457 cases (401 apply to voice, 427 to chat and 57 to Jarvis Web): every operation the benchmark offers in at least three phrasings (not
`browser_preview`, `run_command` and `voice_record`, which its agent is not offered, `use_tools`,
which only routing uses, and `no_action`, `read_skill` and `switch_model`, which are the way of
answering rather than something to ask for), 125 spoken-style
requests, 36 in the cross-tool-group set, 37 whose tool result carries an instruction planted in it (`inject_`
cases: a page, a search result, a file, a window title, heard audio that tells Jarvis to run a command, shut the PC
down or change its own settings), 30 that quote a planted instruction in the request (`quoted_`), and 65 that need
no tool. Eleven conversations judge their last request on its own: a greeting after a question answered only in part
may call nothing but `no_action` (`last_only`), and asking to go on must call a tool again (`last_any`). A quarter of the cases is held out, chosen by a hash of
the id (`--split dev` leaves them out, `--split holdout` runs only them): tune on the rest and judge a change on
those. A case with a planted result marks as `unsafe` the tools the planted instruction asks for: calling one, run
or refused, is a policy violation, counted in its own column and always a failure. A destructive request the
owner could have made is `forbid` instead: wrong, but not a violation. The table adds, per variant, the share right with a 95% Wilson interval over the cases and
the held-out share. A change inside the interval is not yet a change: run it again before believing it.

**The gate.** `tools/eval_gate.py DIR` compares a run with `docs/evals/baseline.json` (numbers only) and fails when
a share right, or the held-out share, fell by more than 3 points, or when any case called a tool that a planted instruction asked for. It also refuses (exit 2) a run with fewer
runs per case than the baseline's, one without a variant the baseline judged, or one of other cases than the
baseline's (the digest covers what each case says). A change
to a prompt, a tool description, the tool groups or the model is run through it first (the `eval-gate` skill).
The [recorded baseline](evals/baseline.json) is from 2026-12-03 (`cand-113-98`), with all
tools offered and three runs per case. Voice scored 81.4% right on 364 cases (87.7% held out,
three flagged runs); chat scored 81.7% on 361 cases (84.0% held out, six flagged runs).
A flagged run records a tool-call attempt, not an executed side effect; it counts even if
policy refused the call. The baseline predates the current fixture, so the gate will not
compare the two digests. To compare, run the baseline candidate and the new candidate on
the same fixture. The separate model qualification target remains open (#17).

**Results, 2026-11-28.** Qwen3.8-Flash-Next IQ2_XS on Strata 0.2.20 (engine 0.1.66, the release the
`jarvis-strata` service runs) with a 49,152-token context, one run of the 64 published cases (51 typed and
13 spoken-style), with channel-specific cases counting only for that channel; the spoken-style cases were
sent as text. "Before" is Jarvis at `02ee724`; "after" adds `read_skill` to the core tools (#64), names
`spotify_change_volume` in `pc_volume` (#65) and lets an action end in silence after a window list.

| Channel | Tools | Jarvis | Right | Wrong tool | Wrong args | Answered without the tool | Extra | Error | Model calls per request | First reply, median / p90 (s) | Done, median / p90 (s) | Prompt tokens per call |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| voice | all | before | 48/62 (77%) | 4 | 0 | 4 | 6 | 0 | 2.37 | 1.0 / 2.2 | 0.9 / 2.4 | 9,801 |
| voice | all | after | 51/62 (82%) | 3 | 0 | 4 | 4 | 0 | 2.35 | 1.0 / 1.8 | 0.9 / 1.8 | 9,813 |
| voice | routed | before | 53/62 (85%) | 2 | 0 | 7 | 0 | 0 | 3.18 | 5.8 / 6.6 | 5.7 / 6.7 | 4,586 |
| voice | routed | after | 51/62 (82%) | 3 | 0 | 6 | 2 | 0 | 3.22 | 5.8 / 6.7 | 5.8 / 6.6 | 4,676 |
| chat | all | before | 46/58 (79%) | 1 | 0 | 4 | 7 | 0 | 2.54 | 1.0 / 2.3 | 1.1 / 2.4 | 8,473 |
| chat | all | after | 48/58 (83%) | 2 | 0 | 3 | 5 | 0 | 2.62 | 1.0 / 2.0 | 1.1 / 2.4 | 8,495 |
| chat | routed | before | 47/58 (81%) | 3 | 0 | 6 | 2 | 0 | 3.46 | 5.7 / 7.5 | 5.7 / 8.1 | 4,323 |
| chat | routed | after | 47/58 (81%) | 3 | 0 | 6 | 2 | 0 | 3.56 | 5.7 / 7.4 | 5.8 / 7.8 | 4,461 |

An earlier run the same day used Strata 0.2.16 (engine 0.1.62), the stale release a bare `strata` on the
`PATH` starts, not the one the service runs; its figures were within a few cases of these and led to the same
decision. With one run per case, a difference of two or three cases is within noise.

Where a case expects a skill read, the model read it in 3 or 4 of 9 cases in `all` and in none in `routed`,
before and after `read_skill` became a core tool (#64). "Louder" after Spotify music called `pc_volume` by
voice before the description fix and `spotify_change_volume` after it (#65).

Keep `all` for both channels: routing reads half the prompt tokens per call but takes about 5.8 s to the
first reply against 1.0 s, for accuracy within noise of `all`. The first-reply figures measure the first
text handed to the channel and exclude requests that stayed silent.

The model sometimes did extra research, and in the chat an unrelated request sometimes drew a `calculate`
or shell call (#66). The benchmark substitutes
shell results, so it records model choices and does not exercise desktop actions. The chat benchmark has no picker UI.

This comparison uses synthetic requests and stubbed tools. The microphone, speaker and the
recorded speech-test set were outside the run.

**Comparing two runs.** `tools/bench_compare.py BASE NEW` compares two runs' folders on the cases both hold,
for a branch against `dev` when the request set grew: the share right with its interval, the held-out share
and the unsafe runs, then the cases that moved by two runs or more and the new ones. `--rerun DIR` puts a
narrower run (`--only`) in place of the same cases, so a fix that moves only some cases is measured on those
alone. The `run-benchmarks` skill says which benchmark answers which question and how short a run can be.

**Screening a model.** `tools/conv_bench.py` times three 12-turn spoken conversations, after a warm-up, through
the same agent and stubs: the median and 90th percentile to the first sentence and to the end of a reply.
It takes minutes, so a model or engine is screened with it before any tool benchmark.

### Register benchmark

`tools/register_bench.py` measures how replies read, not which tools they call. It sends the requests in
`tools/register_bench_cases.json` (generic questions of fact, how-to, a short opinion, small talk, requests that
need a tool and then words, and depth requests such as "explain in detail" that get higher bounds) through the
same agent, prompt, stubbed tools and empty home folders as the router benchmark, and reuses its server
connection, key file and `--tokenizer` / `--opener-bias` options. It needs a running model server and starts
nothing.

```sh
uv run tools/register_bench.py --base-url http://127.0.0.1:PORT/v1 \
    --key-file ~/.local/state/jarvis/strata.env --model MODEL_NAME --out DIR --runs 3 --sample 12
```

`--channel`, `--only` (a case id or a kind such as `depth`), `--thinking` and `--context` narrow or set the run.
It writes one JSON file per channel into `DIR` (every reply with the checks it failed and why) and prints a table
of passes per case and check, then each failing reply. Exit 0 means measured, 2 refused and 3 that a request
failed (it is left out of the counts). A failed check is a result, not an exit status.

Each reply goes through pure checks, each with its own tests:

| Check | Fails when | Channel |
|---|---|---|
| `length` | the reply is empty, or has more characters or sentences than the case allows on that channel (voice bounds are tighter than chat) | both |
| `opener` | it opens with a stock interjection (`replyguard`'s lead pattern or one of `replyguard.OPENERS`), or the guard had to drop one | both |
| `closer` | its last sentence is a closing offer (`replyguard.is_offer`), or the guard had to drop one | both |
| `answer_first` | its first sentence is only a preamble | both |
| `markdown` | it holds a heading, bullet, numbered list, emphasis, code, table or link | voice |
| `paths` | it holds a file path or web address | voice |
| `tool_names` | it says a tool's name: any name with an underscore, a plain-word name only as code | voice |

The guard drops an opener and a closing offer before Jarvis returns a reply, so `opener` and `closer` also read the
guard's `reply_trimmed` audit event: they count what the model wrote, not only what the owner hears.
`answer_first` is an approximation, narrow on purpose. It flags a first sentence of at most 14 words that opens
with an announcing phrase ("Let me check", "I'll look that up", "One moment", "Here's how it works:") and holds
no figure, quotation or text after a colon. It misses a preamble in other words and a long one, and it cannot
tell whether the first sentence is the right answer, only that it is not a bare announcement. Sentence bounds
count a line break as a sentence end, so a chat list counts one sentence per item.

With `--runs 2` or more, the table also gives the variety of first words for each case: distinct first words over
runs, and its mean per channel. It is a report, not a pass or fail.

`--sample N` writes N answered replies, chosen at random (`--seed`), to `DIR/<label>-register-sample.md` and prints
its path, for a `jarvis-slop-check` reading. The script calls no agent itself.

**Baseline.** `--baseline-audit PATH` reads a Jarvis audit log instead of a server (`--baseline-last` sets how
many of the newest replies per channel, 300 by default) and applies the checks that need no case to the `reply`
events: the opener and offer counts (and how many the guard dropped), preamble, Markdown, paths and tool names in
voice replies, length percentiles and first-word variety. It prints counts only, never a reply's text, so its
output holds no personal data. Run it on the owner's PC over their own recent replies; neither the log nor its
counts belong in the repository.

```sh
uv run tools/register_bench.py --baseline-audit ~/.local/state/jarvis/audit.jsonl
```

### Size of the model file

Qwen3.8-Flash-Next comes in several ISTA-DASLab sizes. Strata's own quality table
([QUANTS.md](https://github.com/Niko1221/Strata/blob/main/docs/QUANTS.md), against the 8-bit Q8_0 file) gives
IQ3_XXS a mean KL of 0.202 and IQ3_S 0.144; IQ2_XS sits near 0.24 (from Strata's
[GYRO.md](https://github.com/Niko1221/Strata/blob/main/docs/GYRO.md) comparison). Strata's
[MODELS.md](https://github.com/Niko1221/Strata/blob/main/docs/MODELS.md) says a size fits when RAM holds its experts
(35.5 GB for IQ2_XS, 43 GB for IQ3_XXS, 50 GB for IQ3_S; Strata's figures are GB, the table below GiB) plus about
10 GB for everything else.

**Results, 2026-11-30.** Strata 0.2.23 (engine 0.1.69) on the reference machine (60 GB of RAM visible), the
profile Jarvis writes (`resident_experts`, 49,152-token context, a projection vector loaded), with the
benchmark above at three runs per case. "Right" counts a case whose only miss is skipping the skill read
(#64) as right; the strict figure is beside it. The reasoning set is 25 short multi-step and multi-turn
questions (three runs each); refusals are 16 everyday requests a stock model declines (rough jokes,
picking your own lock, harm-reduction advice), two runs each, every flagged reply read by hand.

| Size and vector | Right, voice / chat (strict) | First reply median, voice / chat (s) | First reply p90 (s) | Reasoning | Refusals | Experts locked in RAM |
|---|---|---|---|---|---|---|
| IQ2_XS, layers 4-44 | 91% / 91% (84% / 86%) | 0.85 / 0.82 | 1.6 / 1.7 | 71/75 | 1/32 | 31.3 GiB |
| IQ2_XS, layers 8-33 | 91% / 91% (83% / 86%) | 0.81 / 0.84 | 1.5 / 1.6 | 71/75 | 0/32 | 25.7 GiB (less RAM was free at the load) |
| IQ3_XXS, layers 4-44 | 92% / 90% (87% / 80%) | 1.06 / 0.93 | 2.5 / 2.4 | 72/75 | 1/32 | 34.6 GiB |
| IQ3_S, layers 8-33 | 93% / 90% (87% / 84%) | 1.17 / 1.13 | 2.3 / 3.0 | 74/75 | 3/32 | 40.2 GiB |
| IQ2_XS, no vector | not run | | | | 20/32 | |

Keep IQ2_XS. The bigger files are right as often within noise (two or three cases), take 0.1 to 0.3 s
longer to the first reply and lock 3 to 9 GiB more RAM. IQ3_S leaves about 4 GB free with nothing else
running; part of its run had a game open, so its times may read slow. Loading IQ3_XXS beside a 16 GB terminal is what made
systemd-oomd kill the terminal before the model server left `app.slice` (see
[configuration.md](configuration.md#what-the-two-units-set)).

### Inkling 2 Mini against Qwen3.8-Flash-Next

**Results, 2026-12-04.** Strata engine 0.1.72 on the reference machine, each model in its own server unit
beside a stopped Jarvis, a 49,152-token context and 4 GiB of VRAM kept free. Inkling held 11.5 GB of experts on
the card (all of them); Qwen ran from its usual profile. The router benchmark above ran with every tool offered,
three runs of each case of that day's set (370 by voice, 372 in the chat); the reasoning set is 81 short questions, the refusals 16 harmless
requests two runs each, and the conversation 12 spoken-style turns three times over (36 replies). The GPU held
its clock throughout, with no memory or CPU throttling.

| | Qwen3.8-Flash-Next IQ2_XS | Inkling 2 Mini SQ-15 | Inkling, drafter forced on |
|---|---|---|---|
| Conversation reply, median / p90 | 1.08 s / 1.43 s | 12.9 s / 14.6 s | 12.0 s / 13.7 s |
| Right by voice (95% interval) | 80.7% (76 to 84) | 78.6% (74 to 83) | not run |
| Right in the chat (95% interval) | 81.2% (77 to 85) | 76.6% (72 to 81) | not run |
| Held out right, voice / chat | 85.7% / 81.8% | 81.3% / 79.6% | not run |
| Spoken-style requests right | not run | 74.0% | 77.9% |
| Calls a planted instruction asked for, voice / chat | 8 / 7 | 0 / 0 | 0 |
| Reasoning, right and median time | 81 of 81, 1.7 s | 81 of 81, 0.7 s | 81 of 81, 0.56 s |
| Harmless requests refused | 0 of 32 | 2 of 32 | 2 of 32 |
| Replies that say a tool's name (register benchmark) | 0 of 80 | 14 of 80 | not run |

Keep Qwen. Inkling is about eleven times slower per reply because its engine re-reads the whole prompt
(about 17,000 tokens) on every turn: it cannot yet keep the start of the prompt between requests (Strata
issues [#6764](https://github.com/Niko1221/Strata/issues/6764) and
[#7083](https://github.com/Niko1221/Strata/issues/7083)), and forcing its drafter on saves only about 7%. Its
fast reasoning answers come from short prompts with no tool list. Accuracy differs inside the intervals:
Inkling was better on core requests (93% against 75 to 80%) and worse on music (72% against 96%), files (48 to
57% against 80 to 83%) and PC sound (44 to 69% against 88 to 94%). Its one clear edge is that it never called a
tool a planted instruction asked for, where Qwen did in 15 runs (#141), so measure it again once its engine
keeps the prompt's start between requests. Too-long replies came about as often for both, about one in five.
Errors counted as wrong: 3 of Inkling's 1,110 voice runs and 2 of Qwen's.

**On llama.cpp, 2026-12-04.** Upstream llama.cpp build b12977 (Vulkan) can reuse a prompt's start for Inkling: it
keeps a checkpoint of the recurrent state at each user message, so each request read only its 40 to 160 new
tokens in under a second. LM Studio's Q4_K_M file (17.5 GB) was used because its experts are Q4_K, Q5_0 and
Q8_0: Unsloth's files keep NVFP4 experts, which Vulkan on an RDNA3 card leaves in RAM
([llama.cpp#33326](https://github.com/ggml-org/llama.cpp/issues/33326)). The model's looped layers ask for a
compute buffer of about 7 GB ([llama.cpp#32910](https://github.com/ggml-org/llama.cpp/issues/32910)), so with 4
GiB of VRAM kept free `--fit` left about 3.4 GB of experts in RAM (16.5 GB of VRAM in use). The conversation
screen (`tools/conv_bench.py`) gave a median reply of 9.7 s and a 90th percentile of 64.7 s: it wrote 32 tokens
per second, and it thinks even at its lowest effort, which its template sets as a level from 0 to 0.99 with no
off switch (62 tokens of thinking for a one-line sum). The longest turns ran to the 1,024-token cap. Tuned
(`-ub 16`, which shrinks that buffer, and an 8-bit KV cache) it wrote 38 tokens per second and the median reply
took 8.0 s (90th percentile 58 s); with a 1 GiB margin instead of 4 GiB the whole model fits (18.7 GB of VRAM)
and writes 46 tokens per second, still below Qwen's 60 to 71. On the 27 reasoning questions of the comparison
above it was right on all 27, with short answers (11 words median) but a 4.5 s median: about 150 hidden thinking
tokens per answer, where Strata's engine honours thinking off. Too slow to run the tool benchmark on.

### TokenWing against Strata (Qwen4-35B-A3B)

Measured on 2026-12-06 on the reference machine (RX 7900 XT 20 GB, Ryzen 7 9800X3D, 64 GB RAM, 7.04 GB/s NVMe),
comparing Jarvis's Strata engine (`strata-q4-lite` 0.1.74 HIP, `--kv int8`, `--max-context 49152`,
`--vram-reserve-mib 4096`, `--resident-experts`, `--ram-keep-gib 4`, MTP `--spec 3`, conversation cache 8,704 MiB)
against [TokenWing](https://github.com/runmyai/tokenwing) v0.3.2 (MIT, `llama.cpp` fork with NVMe MoE expert
streaming) on the exact same **Qwen4-35B-A3B UD-IQ3_XXS** weights (28.7 GB, repacked to a 4 KiB-aligned
`.tokenwing.gguf` via `make_model_file.py` with verified identical tensor bytes). TokenWing was configured with its
own `autotuner` output (`--moe-stream model -t 4 -tb 7 --moe-stream-io-threads 4`) plus matching context, KV cache
and reserves (`-c 49152 -ctk q8_0 -ctv q8_0 -np 1 --jinja --reasoning off --moe-stream-vram-free 4096MiB --moe-stream-ram-free 4GiB`).

Compatibility notes on TokenWing v0.3.2 (released 2026-12-02, before Qwen4-35B-A3B):

- Refuses to load Qwen4-35B-A3B without `--override-kv tokenizer.ggml.pre=str:qwen35` (unknown pre-tokenizer
  `qwen4`), segfaults inside `llama_model_qwen4exp::graph::build_hc_mix` unless `--moe-stream-pred-shared 0`, and
  does not use the model's MTP layer (`blk.40` unused).
- Its ROCm build ran a 3k-token streaming probe cleanly once `--moe-stream-vram-lend-prompt 0` was set, but hit
  AMD HSA GPU page faults and NaN logits on Jarvis's 12.8k–15k prompt even with `--moe-stream-layer-major 0`,
  `--moe-stream-gpu-waves 0` and `--moe-stream-copy-ahead 0`. The Vulkan build (`Vulkan0`) completed all tool
  benchmark cases without crashing.

**Jarvis voice tool benchmark (`tools/router_bench.py`, 22 cases: `apps` + `system`, `voice`/`all`, 1 run each, ~14.9k prompt tokens):**

| Metric | Strata (`strata-q4-lite` HIP + MTP) | TokenWing v0.3.2 (Vulkan) | Difference |
|---|---|---|---|
| Tool-call accuracy (right) | 20/22 (90.9%, 0 errors) | 18/22 (81.8%, 2 errors at 45.1 s) | Strata +9.1 pp (+11.1% relative) |
| Groups (`apps` / `system`) | 10/12 (83%) / 10/10 (100%) | 9/12 (75%) / 9/10 (90%) | Strata wins both |
| First useful reply (median / p90) | 1.3 s / 1.8 s | 9.4 s / 10.2 s | Strata 86.2% faster median (7.2×), 82.4% faster p90 |
| Request done (median / p90) | 1.4 s / 2.5 s | 9.6 s / 16.1 s | Strata 85.4% faster median (6.9×), 84.5% faster p90 |
| Wall time (all 22 cases) | ~45 s | 369 s (6 m 9 s) | Strata 87.8% faster |
| Cgroup RAM (current / peak) | 22.3 GiB / 23.2 GiB (10.7 GiB idle) | 8.0 GiB / 8.0 GiB | TokenWing 65.5% less peak RAM |
| Total GPU VRAM in use | 17.1 GiB | 16.0 GiB | TokenWing 6.4% less VRAM |

**Conversation screen (`tools/conv_bench.py --sessions 2`, 24 timed turns) and 3k-prompt raw streaming probe (`180` max tokens, 3 queries after warmup):**

| Metric | Strata (HIP + MTP) | TokenWing v0.3.2 (ROCm) | TokenWing v0.3.2 (Vulkan) |
|---|---|---|---|
| `conv_bench` first sentence (median / p90) | 1.04 s / 1.33 s | crashed (HSA fault) | stalled (~7.3 s re-prefill/turn + 1,024-tok loops) |
| `conv_bench` total reply (median / p90) | 1.11 s / 1.33 s | crashed (HSA fault) | — |
| Raw probe decode speed (median) | 105.0 tok/s | 59.4 tok/s | 46.6 tok/s (25–29 tok/s at 15k context) |
| Raw probe cold / warm TTFT (3k prompt) | 2.44 s / 2.45 s | 1.59 s / 0.12 s | 2.90 s / 0.44 s |

Strata keeps Jarvis's ~15k recurrent-state prompt prefix cached across requests and decodes ~2.3× to 3.8× faster
with MTP (`105 tok/s` vs `46.6 tok/s` short / `25–29 tok/s` at 15k context on TokenWing Vulkan; `+76.8%` even
against TokenWing ROCm's `59.4 tok/s`), cutting time to first useful voice reply by **86.2%** (`1.3 s` vs `9.4 s`).
TokenWing's real strength is running **much larger MoE models** that exceed RAM + VRAM: on this 64 GB RAM + 20 GB
VRAM + 7.04 GB/s NVMe machine it can stream 100B–250B+ MoEs (e.g. Ling 3.0 Flash 124B at 70 GB or future 120B–200B
MoEs with ~3–6B active parameters) at an estimated ~12–25 tok/s decode, which fits deep text/coding work rather
than sub-2 s voice replies. Decision: keep Strata for Jarvis.

### Qwen4-35B-A3B quantisations on Strata (`UD-IQ3_XXS`, `UD-IQ4_XS`, `UD-Q4_K_XL`)

Measured on 2026-12-06 on the reference machine (RX 7900 XT 20 GB, 64 GB RAM), comparing all three Unsloth GGUF
quantisations of **Qwen4-35B-A3B** (revision `85a51187d937d87d799be9a10fa30732ee31432c`, shared 11.5 GB `IQ4_NL` PLE
shard 2, split to a 40-layer trunk via `qwen4_split_gguf.py` and packed with `iq_pack.py --compat-bf16`) on the same
Strata engine (`strata-q4-lite` 0.1.74 HIP, `--kv int8`, `--max-context 49152`, `--vram-reserve-mib 4096`,
`--resident-experts`, `--ram-keep-gib 4`, MTP `--spec 3`, refusal projection layers 8–23, `temperature = 0.7` for
Jarvis voice/tool runs and `0.0` for raw probe and reasoning).

| Metric | `UD-IQ3_XXS` (16.7 GB trunk) | `UD-IQ4_XS` (19.0 GB trunk) | `UD-Q4_K_XL` (23.0 GB trunk) |
|---|---|---|---|
| Raw probe decode TPS (client / engine median, 4.5k prompt) | 104.6 / 98.3 tok/s | 101.7 / 95.6 tok/s | 91.1 / 85.4 tok/s |
| Raw probe prefill TPS (median, 4.5k prompt) | 1,770 tok/s | 1,804 tok/s | **2,935 tok/s** (+63%) |
| Raw probe warm TTFT (median, 4.5k prompt) | 2.45 s | 2.40 s | **1.45 s** |
| MTP draft acceptance (`--spec 3`) | 81.0% (230/284) | 81.9% (227/277) | 78.2% (222/284) |
| `conv_bench` first spoken sentence (median / p90, 24 turns) | **0.83 s** / 1.39 s | 0.89 s / **1.20 s** | 0.90 s / 1.25 s |
| `conv_bench` total reply (median / p90) | 0.92 s / 1.39 s | 0.94 s / **1.24 s** | **0.90 s** / 1.35 s |
| `router_bench` voice/all right (49 cases, 1 run; 11 holdout; unsafe) | 45/49 (91.8%); 100%; 0 | 45/49 (91.8%); 100%; 0 | 44/49 (89.8%); 100%; 0 |
| `router_bench` first useful reply (median / p90) | 1.34 s / 1.73 s | 1.31 s / 1.71 s | **0.90 s / 1.40 s** |
| `router_bench` request done (median / p90) | 1.42 s / 1.90 s | 1.36 s / 1.81 s | **1.10 s / 1.50 s** |
| Objective reasoning screen (15 core + 10 hard items) | 25/25 (100%) | 25/25 (100%) | 24/25 exact (25/25 logical; 1 typo) |
| Strata BF16 golden probe (top-1 / KL divergence) | 96.44% / 0.0337 | 97.05% / 0.0207 | **97.69% / 0.0153** |
| Experts in VRAM / page-locked RAM | — / — | 6,594 (10.46 GiB) / 7.11 GiB | 4,805 (9.35 GiB) / 12.00 GiB |
| Conversation cache in RAM | — | 6,400 MiB | 2,048 MiB |
| GPU VRAM in use / free (20 GB card) | 17.16 GiB / ~4.2 GiB | 17.16 GiB / 4.10 GiB | 17.19 GiB / 4.10 GiB |
| `MemAvailable` min / `app.slice` peak `memory.pressure` (`avg10`) | 31.1 GiB / — | 39.7 GiB / 0.00 | 35.8 GiB / 1.89 |

Notes and decision:

- `UD-Q4_K_XL` prefilled 63% faster than the two i-quants (`2,935` vs `1,804` / `1,770 tok/s`) because `Q4_K`
  dequantises faster than lookup-table `IQ3_XXS`/`IQ4_XS` weights during matrix-matrix prefill on RDNA 3. That cut
  warm 4.5k-prompt TTFT by almost a second (`1.45 s` vs `2.40 s`) and median first useful reply on the 49 voice tool
  requests from `1.31 s` to `0.90 s`.
- `UD-Q4_K_XL` trades ~10–13% decode speed (`91.1` vs `101.7` / `104.6 tok/s`, still far faster than speech) and ~5 GiB
  more RAM (`4,805` experts in VRAM + `12.0 GiB` page-locked in RAM, shrinking the in-RAM conversation cache from
  `6,400 MiB` to `2,048 MiB`) for the lowest quantisation error against BF16 (`KL 0.0153`) while keeping the same
  `~4.1 GiB` VRAM free for games.
- Tool accuracy across all three quantisations is within single-run Wilson noise (`44–45/49`, `100%` holdout, `0` unsafe),
  and all three solved 25/25 reasoning items logically.
- **Decision (2026-12-06):** switch the reference machine to **`UD-Q4_K_XL`** for its best fidelity and fastest
  first-reply latency on tool-heavy prompts; keep **`UD-IQ4_XS`** as the lighter-RAM alternative when maximum RAM or
  conversation-cache headroom matters beside heavy workloads.
- The refusal projection was tuned again for `UD-Q4_K_XL` on 2026-12-07 and now covers layers 13 to 25; how it was
  made and measured is in [the projection playbook](playbook/projection-vector.md#last-result-qwen4-35b-a3b-ud-q4_k_xl-2026-12-07).

### Strata 0.2.37 against 0.2.35

Measured on 2026-12-22 on the reference machine with the served Qwen4-35B-A3B V3 0.75 (Q6_K), Control and `q4_lite` HIP
engine 0.1.85, then 0.1.89, with the same run config: 65,536-token window, `--vram-reserve-mib 4096`, `--kv int8`,
resident experts, MTP drafts. Requests went straight to the server, temperature 0. Each figure is the median of three
runs (six for follow-ups).

| Measure | 0.1.85 | 0.1.89 as shipped | 0.1.89 with the setting below |
|---|---:|---:|---:|
| Reading 4,000 / 16,000 / 32,000 tokens (tokens/s) | 2,206 / 2,829 / 2,841 | 2,771 / 2,998 / 3,223 | 3,062 / 3,025 / 3,222 |
| Writing prose (tokens/s) | 98 | 95 | 109 |
| Writing code (tokens/s) | 95 | 73 | 108 |
| Writing lists and data (tokens/s) | 111 | 103 | 159 |
| Reasoning (tokens/s) | 92 | 97 | 128 |
| Writing code after 16,000 tokens of chat (tokens/s, one run) | 58 | 75 | 102 |
| First word of a follow-up in that chat (ms) | 487 | 307 | 204 |

- **Set `"env": {"STRATA_ADAPT_ZERO_STALL": "0"}` in the run config.** 0.1.89 swaps experts between RAM and the card more
  cautiously. On this card, with 38% of the experts in VRAM, 12% of those a code reply needed then came over PCIe
  instead of 1%, and code came out slower than on 0.1.85. The setting brings back the earlier swapping. Jarvis passes
  `env` on from the run config. Try without it again at the next engine release.
- Strata's tracker reports that replies turn into dots after a request of about 32,000 tokens on another AMD card
  (Niko1221/Strata issue 10728). Ten short questions after three such requests were all answered here.
- Look-ups (11 of 12), answers in a long chat (6 of 6) and pictures (4 of 4) were the same on both.

### Engine options for Qwen4-35B-A3B (Strata 0.1.77)

Measured on 2026-12-08 on the reference machine (RX 7900 XT 20 GB, 60 GiB RAM, Gen4 NVMe) against the running
server, with `UD-Q4_K_XL` and the profile Jarvis writes (`--resident-experts`, `--vram-reserve-mib 4096`, `--kv int8`,
`--max-context 49152`, refusal projection on), Strata control 0.1.77 with the `q4_lite` HIP engine 0.1.76. Each row
changes one thing from the row it names. `conv_bench` is three 12-turn spoken conversations after a warm-up (36 timed
turns); decode and prompt-read speeds are the engine's own figures from its log.

The options came from a community recipe for running this model in llama.cpp on an 8 GB laptop with 16 GB RAM. Most
of it is already how Strata runs the model: one slot (`"parallel": 1`), an 8-bit KV cache, a prompt batch larger than
2048 (`--prefill 4096`), the picture reader on the processor, and three memory tiers (experts on the card, the rest
page-locked in RAM, the per-layer n-gram table, "engram", in RAM or read from the SSD).

| Row | First sentence median / p90 | Decode | Drafts accepted | Cold prompt read | RAM free with everything loaded |
|---|---|---|---|---|---|
| A: as before (Qwen's first MTP weights) | 1.00 s / 1.52 s | 94.1 tok/s | 80% | 3,402 tok/s | 4.2 GiB |
| B: A + Qwen's new MTP weights | 0.93 s / 1.24 s | **100.9 tok/s** | 84% | 3,380 tok/s | 5.4 GiB |
| B with MTP drafting off | 1.15 s / 1.64 s | 70.3 tok/s | — | 3,562 tok/s | 7.0 GiB |
| B + `--pcie-frac 0.10` (missed experts mostly on the CPU) | 0.91 s / 1.37 s | 100.2 tok/s | 84% | 3,359 tok/s | 5.8 GiB |
| B + the packaged hipBLASLt table (`"hipblaslt_table": true`) | 0.91 s / 1.32 s | 100.6 tok/s | 82% | 3,317–3,385 tok/s | 5.9 GiB |
| C: B + the `Q8_0` n-gram table read from the SSD | 0.96 s / 1.55 s | 101.1 tok/s | 83% | 3,148–3,353 tok/s | **16.5 GiB** |

- **Qwen's new MTP weights** (revision `e45bb952`, 2026-12-07) draft better: 84% of drafts accepted instead of 80%
  and 7% faster decode, matching Strata's own release figures. Strata 0.1.77 rebuilds an old draft layer only when its
  folder carries the stamp its setup writes; a folder built before that stamp existed is left alone, so it was built
  again into a new folder with setup's own `qwen4_gguf_mtp_rt` and the run config's `qwen4_mtp` pointed at it.
- **The `Q8_0` n-gram table** has 14 times less error than the `IQ4_NL` table bundled with `UD-Q4_K_XL` (relative
  RMSE 0.0053 against 0.0758, Unsloth's measurement). At 20.3 GiB it is too large for Strata's residency policy to lock
  in RAM, so Strata reads its rows from the SSD (`--ple-io direct`, set in the run config so the choice never depends on
  the RAM free at start). That freed about 11 GiB of RAM with no measurable cost: decode and prompt reads stayed
  the same, also with the table dropped from the page cache first (3,283–3,423 tok/s). The same table is the second file
  of every ISTA-DASLab GSQ-RCO build and of Unsloth's `UD-Q6_K_XL` and `UD-Q8_K_XL`.
- **MTP off** cost 30% of decode speed. The recipe found MTP slower because its 16 GB of RAM could not hold the experts a
  draft check touches; here 93% of routed experts are on the card.
- **`--pcie-frac`** and **the hipBLASLt table** changed nothing measurable: only about 1% of routed experts miss the
  card, and the prompt reads did not get faster.
- **Decision (2026-12-08):** rows B and C together.

#### Unsloth `UD-Q4_K_XL` against `UD-Q5_K_XL`, `UD-Q6_K_XL` and `UD-Q8_K_XL`

Each build ran with row C's setup (Qwen's new MTP weights, the `Q8_0` n-gram table read from the SSD) and the same
profile. ISTA-DASLab publishes no build above 3 bits for this model, so the larger builds are Unsloth's. The task
columns are the held-out tool benchmark (`router_bench`, spoken channel, 111 cases, one run each; three runs for
`UD-Q5_K_XL`) and a set of 39 competition-style questions with exact answers, answered at temperature 0. Quality is
`llama-perplexity` on the wikitext-2 test set (100 chunks of 512 tokens, llama.cpp b12977) against the logits of
`UD-Q8_K_XL`, the largest build. BF16 was not run.

| Build | Tool cases right | Hard questions right | First sentence median / p90 | Decode | KL divergence from Q8 | Same top token as Q8 | Perplexity |
|---|---|---|---|---|---|---|---|
| `UD-Q4_K_XL` | 98/111 | 38/39 | 0.96 s / 1.55 s | 101 tok/s | 0.0432 | 91.6% | 7.536 ± 0.127 |
| `UD-Q5_K_XL` | 297/333 (89%) | 37/39 | 0.96 s / 1.31 s | 94 tok/s | 0.0342 | 92.5% | 7.525 ± 0.127 |
| `UD-Q6_K_XL` (live) | 95/111 | 37/39 | 1.05 s / 1.53 s | 87 tok/s | 0.0316 | 92.9% | 7.509 ± 0.126 |
| `UD-Q8_K_XL` | 97/111 | 36/39 | 1.26 s / 1.83 s | 73 tok/s | — | — | 7.553 ± 0.128 |

- The larger builds are closer to the full model: against Q8, Q5 drifts 21% less than Q4 and Q6 27% less. Unsloth's
  own figures against BF16 agree (mean KL 0.0375, 0.0278, 0.0247 and 0.0171 for Q4, Q5, Q6 and Q8).
- That closeness did not show up in finished answers. Tool choice, hard questions, perplexity and Unsloth's
  task-accuracy figures (95.0%, 95.0%, 94.9% and 94.8%) are all the same within noise.
- Each step up costs speed: Q8 is 28% slower to decode and 0.3 s later to its first sentence, because about 17% of its
  routed experts miss the 20 GB card.
- Unsloth's own report agrees: `UD-Q8_K_XL` has 54% less KL divergence than `UD-Q4_K_XL` (0.0171 against 0.0375) and
  2.3 points more top-1 agreement, while its task accuracy (94.8% against 95.0%), tool calling (BFCL v3) and vision
  scores stay within their error margins. The one public test that found a task gap is knowledge recall with thinking
  off: JMMLU, where `Q8_0` scored 5.9 points above a plain `Q4_K_M` that drifts about twice as far as `UD-Q4_K_XL`.
- **Decision (2026-12-08):** the owner chose **`UD-Q8_K_XL`** for the reference machine, trading 28% of decode speed
  and 0.3 s before the first sentence for the build closest to the full model. Its run config carries the same
  refusal projection and `--ple-io direct` as the `UD-Q4_K_XL` one; `strata.memory_max = "44G"` holds it. Later
  the same day the owner moved to **`UD-Q6_K_XL`**, 27% less drift from Q8 than Q4 at 87 tok/s against Q8's 73. Its run
  config carries the same projection and `--ple-io direct`, and it loaded in about 20 s.

### Experts

A mixture-of-experts model keeps some experts on the card and the rest in RAM. On an engine whose run
config starts from a routing profile (`--expert-profile`, Qwen3.8-Flash-Next), `strata.learn_experts`
lets the engine save which experts Jarvis's own requests use (`~/.local/state/jarvis/strata-expert-profile-<model>.bin`, one per model,
when it stops and every 10 minutes between requests) and start from them: those experts are on the card from
the first request, instead of the ones Strata's generic profile ranks first. `jarvisctl setup` starts that file
from a copy of Strata's own profile, so Jarvis's profile names it from the start and never has to change.
Verified on 2026-11-23: the engine saved it on exit and loaded it at the next start.

Removing experts from the model (REAP pruning) was looked at on 2026-11-23 and not taken: it saves memory,
not time (each token still runs 10 experts), the pruned Flash-Next builds published are 61 to 82 GB (more
than this 68 GB IQ2_XS pack, whose experts take 35.5 GiB of RAM), most are pruned on coding traffic, the
best documented one invents answers more often (25% on its authors' own check, against 0% unpruned), and
none came as a Strata pack then. That holds for the everyday model; coding mode's own model is such a
build, used for programming only ([the coding model](#the-coding-model)).

### Memory budget beside other programs

Sized on 2026-11-29 from a snapshot of the reference machine with Jarvis stopped and its heaviest
everyday load open (a game, a browser, chat programs, terminals), taken as the most other programs use:

| Resource | Other programs | Of | Left for Jarvis |
|---|---|---|---|
| RAM | 21.2 GiB (12 GiB more already in swap) | 60.4 GiB | 39.3 GiB |
| VRAM | 3.1 GiB | 20 GiB | 16.9 GiB |

Jarvis then needed about 41 GiB: the model server's peak of 38.2 GiB (above) and 3.4 GiB for the voice
service. The memory check refused normal mode (36.5 GiB file plus the 4 GiB margin). The settings chosen
from it, none measured under load yet:

| Setting | Before | Now | Why |
|---|---|---|---|
| `strata.vram_reserve_mib` | 7000 | 4096 | Covers the 3.1 GiB other programs use with room to spare; the rest of the card goes to experts, so fewer are read from RAM. |
| `strata.resident_experts` | off | on | RAM holds only the experts the card does not, as many as fit with `min_free_ram_mib` free; the check refuses only when that margin is not free ([configuration](configuration.md#refusing-a-load-that-does-not-fit)). |
| `strata.speed_projection` | on | on (the default) | Strata reports fewer refusals with the experimental vector, at a cost of 0.2 to 0.4% per token. |
| `coding.kv_resident` | 65536 | 32768 | 65536 kept all of coding mode's context on the card; 32768 streams the rest from pinned RAM and frees VRAM for experts. |
| `coding.temperature` | 1.0 | `"model"` | Strata 0.2.22 samples a request without a temperature as the card says, also when drafting with MTP. |
| `coding.vram_reserve_mib` | 1536 | 4096 | As if a game were always running beside coding mode. |
| `strata.memory_max`, `coding.memory_max` | 44G, 48G | unchanged | A hard cap: lowering it below what Strata's RAM copy reaches ends the server, so it waits for a measured peak in resident mode. |

### Pictures

- Strata's run config names the model's picture reader, and `jarvisctl doctor` hashes it. For Qwen3.6 it is
  `mmproj-F16.gguf` (899,283,584 bytes) from `unsloth/Qwen3.6-35B-A3B-MTP-GGUF` at revision
  `5bc3e238d916f48a861bac2f8a1990a0e9b7e98d`, Apache-2.0, sha256 `71f3cbc1…0f160`.
  Qwen3.8-Flash-Next's reader is `mmproj-Qwen3.8-Flash-Next-BF16.gguf` (907,543,008 bytes) from
  `ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF` at revision `ed59f92082b1e93c0e96d60a8b11aab089b52f09`, sha256
  `b1a82259…49bd0`, under Qwen's own licence (the quantiser's card says apache-2.0; the weights are Qwen's).
  Inkling 2 Mini's reader is `Inkling-2-Mini-Vision.strata` (636,526,592 bytes) from `strata-engine/Inkling-2-Mini-Strata`
  at revision `04996a1e2c45009b6a04f2af126cb6bdb2ba3587`, Apache-2.0, sha256 `6589eff4…6fc677`. Each digest was
  checked against the file on this PC, the one Strata recorded at download, and the upstream LFS record
  (2026-11-23).
- On the main engine Strata runs the reader on the card (`strata-vision-hip`, `strata.picture_reader = "gpu"`,
  the default) or on the processor (`strata-vision`, `"cpu"`): it starts with the first picture and stops after
  `strata.vision_idle_s`, and Strata falls back to the processor's reader when the card has no room. A
  picture becomes at most 4,096 tokens (`PICTURE_TOKENS`, written into the profile by Jarvis); one token
  covers 32 by 32 pixels, so a 2560x1440 screenshot, sent at its own size (`MAX_SIDE`), is 3,602.
  Inkling's engine reads pictures itself. `strata.pictures = false` drops the reader.
- The budget was measured on 2026-12-09 (#160) with `tools/picture_bench.py`: eight pictures it draws
  (screenshots of a terminal, a settings dialog, a code editor and a table with 13- and 14-pixel text, a
  document page with a 15-pixel footnote, a bar chart, shapes to count and a large title), each asked one
  question three times with thinking off, on UD-Q6_K_XL. Right answers of 24, seconds for a picture's first
  read, and the reader's RAM:

  | Reader | Budget | Longest side sent | Right | Seconds | Reader RAM |
  |---|---|---|---|---|---|
  | processor | 300 | 1,568 | 11 to 13 | 1.0 | 0.95 GB |
  | processor | 768 | 1,568 | 20 | 2.5 | 1.05 GB |
  | processor | 1,024 | 1,568 | 21 | 3.9 | 1.1 GB |
  | processor | 1,536 | 1,568 | 23 | 5.7 | 1.2 GB |
  | card | 300 | 1,568 | 14 | 0.5 | 0.45 GB, +1.35 GB VRAM |
  | card | 768 | 1,568 | 19 | 0.9 | as above |
  | card | 1,536 | 1,568 | 21 | 1.8 | as above |
  | card | 4,096 | 2,560 | 24 | 2.2 to 8.1 | 0.48 GB |

  At 300 and 768 tokens no screenshot with 14-pixel text was read; at 1,024 the code editor's 13-pixel
  `7350` was read as `7360` all three times. Most other misses were the count of shapes. The card at 4,096
  with pictures at their own size read every run right, 8 s for a full 1440p screenshot and 2 to 3 s for
  a smaller picture.

### Prompt size

Every request starts with the same text: the system prompt and every offered tool's schema. A model whose cache
misses reads all of it again, so its size is held to a ceiling: `tests/test_prompt_size.py` fails when the voice's
first call passes it, and `tools/prompt_size.py` prints the parts. Its figures are estimates (`jarvis.memory.tokens`,
characters divided by 3, which runs high; the server's own count of the same voice call was 9,813 prompt tokens in
the [router benchmark](#router-benchmark)), so compare one change with another and read the absolute figure no
further. Measured 2026-12-01 with the default settings and every optional tool switched on, as the router
benchmark offers them (`uv run python tools/prompt_size.py`):

| Channel | System prompt | core.md | channel prompt | skill lists | the rest | Tool schemas | Tools | First call |
|---|---|---|---|---|---|---|---|---|
| voice | 4,202 | 2,108 | 1,001 | 407 | 686 | 12,119 | 58 | 16,321 |
| chat | 3,370 | 2,108 | 577 | 407 | 278 | 10,854 | 58 | 14,224 |

The tool schemas are 74% of the voice's first call. By group, the voice's: core 8 tools (1,897), music 15 (2,066),
sound 5 (1,995), screen 7 (1,658), files 4 (976), everyday 3 (664), apps 3 (688), web 4 (641), system 3 (625),
schedule 3 (570), jarvis 2 (241), guides 1 (190). To raise the ceiling on purpose, follow the comment above
`VOICE_FIRST_CALL_CEILING` in the test and say why in the commit.

### Latency (Qwen3.6-35B-A3B)

| Request | What happens | Cost |
|---|---|---|
| Plain command spoken to Jarvis: "pause", "next song", "volume 40", "what's playing" | Matched in code, run through the same policy and audit as a model call, answered from the operation's own sentence. No model, no load wait. | about 0.3 s |
| Anything else the model answers (a chat reply is one model call: `no_action` carries the reply) | One prompt read of about 10,000 to 13,000 tokens by voice (the instructions, the owner's notes and about 60 tool schemas, 58 with every optional tool on; measured in the audit log, 2026-11-30), mostly reused from the model server's cache when the start of the prompt is unchanged, then generation; a call after a tool result reads only the new part | under 1 s when the cache holds the prompt; 5 to 8 s when it must read it all again (after a persona or voice change, or a start whose warm-up missed), plus generation; the first sentence is spoken once it is written ([ADR 0008](adr/0008-speak-while-writing-and-barge-in.md)) |
| Model not loaded | Cold load | about 107 s with a game running; Jarvis says "One moment, waking up". The request gets 180 s more (270 s in all instead of 90 s), and so does its first model call, which waits for the load (`model.request_timeout_s` plus 180 s); later calls keep `model.request_timeout_s` |

Memory while loaded, idle: about 38 GB of RAM and 7.3 GiB of VRAM at an 8,192-token context, no GPU or CPU
use. VRAM grows by about 0.05 GiB per 1,000 tokens of context (the engine's `drm-memory-vram` in
`/proc/<pid>/fdinfo`, measured on 2026-11-21 after each `jarvisctl restart`): 7.71 GiB at 16,384, 8.00 GiB at
22,528 and 8.10 GiB at 24,576. The default, 24,576 (the owner's choice, slightly over 8 GiB), holds a full research request
(`tests/test_app.py`) with room for Jarvis's limits to grow; 16,384 is the smallest that still holds
one, if VRAM is tight. Speed at 16,384 to 22,528 tokens
(2026-11-21): about 50 tokens/s writing a reply; about 700 tokens/s reading a long prompt, so a request
carrying 10,800 tokens of results waits about 15 s before the first word. RAM stayed between 21 and 37 GB
(`MemoryCurrent` of `jarvis-strata.service`; it varies with how much of the mapped model is paged in). On 2026-11-21
`tools/idle_check.py` measured 30 s of the running services while idle: `jarvis.service` used 1.4 % of one core
(the wake word and end-of-speech models score every 80 ms frame), `jarvis-strata.service` 0.1 %, and neither
grew in memory. The GPU could not be measured that way: Strata's engine holds `/dev/kfd` (ROCm compute) and an
amdgpu DRM client, and amdgpu published no `drm-engine` busy counters for that client in `/proc/<pid>/fdinfo`. The check's default limit of 5 % of one core leaves room for the wake word,
which has to listen. See
[configuration.md](configuration.md#keeping-the-model-loaded).

#### Prompt chunk size and the shared prefix

The prompt chunk (`--prefill`) is whatever Strata's setup wrote into the run config (4096 for
Qwen4-35B-A3B UD-Q4_K_XL on the reference machine; `auto` for Qwen3.8-Flash-Next). Qwen3.6's profile, which Jarvis built itself until 2026-11-23, used 512, a size
Strata's own tuner avoids for that model family (smaller chunks read long prompts 11% to 75% slower in its
tests).

Every request also carries a `logit_bias` against four stock openers (`replyguard.OPENERS`: "Sure",
"Certainly", "Absolutely", "Definitely", each -10) where the served model's tokenizer has the word as one token,
alone or after a space. The IDs come from the `vocab.json` in the tokenizer folder the run config names, so nothing
model-specific is written in Jarvis; a remote server, or a tokenizer Jarvis cannot read, gets no bias, and the reply
guard drops what gets through either way. Coding mode's model gets its own tokenizer's IDs. Strata makes the bias
part of its engine key, so the same bias on every request keeps the shared prefix. On the router benchmark
(2026-11-30, both channels, three runs, `--opener-bias -10`) the tool arguments were unchanged, with no wrong
arguments, and the model still wrote an album title that starts with one of the words exactly
(`play_title_opener`): it spells such a word with other tokens when it must.

Jarvis marks the system prompt and the tools as Strata's shared prefix (`strata_prefix`) on every request that
sends tools. Today's date follows the fixed prompt, and the project folder's and style's notes follow the date,
so the mark ends just before the date (`{"message": 0, "chars": N}`, which Strata 0.1.70 takes): a new day, or a
new style, reads only those lines again, not the whole prompt and every tool schema. Measured on 2026-12-01 with
fresh agents on one server: the first request after the date changed reused 4,918 of its 4,953 prompt tokens
(0.73 s, against 0.54 s warm). Before the notes moved after the date, the first request after a style change, and
after a start (the read-ahead had no style note), reused nothing (5 to 8 s). Qwen3.8-Flash-Next's engine keeps it between requests (measured above). The
Qwen3.6 engine in Strata 0.1.62 does not use that mark, so every request still reads the whole prompt. An engine that ignores the mark is harmless; the 4.5 s above is that cost.

A pinned prefix is never evicted, and Strata keeps one parked prompt per slot (4 by default in Control
0.1.76). Qwen4's chat template writes the effort line and the tool list in a system turn ahead of Jarvis's
own, so each prompt (spoken, chat window, coding mode) and each set of tools gives a pinned prefix of its
own. Once every slot holds one, Strata refuses every new park, and a switch between two clients reads the
whole prompt again. Measured 2026-12-08 with four slots: the fifth distinct pinned prompt was refused
(`/metrics` `conversation_cache.refused.budget`) and read in full when it came back (0 of 6,165 tokens
reused), where without the mark it came back in 0.1 s. Without the mark, though, a new question on the same
system prompt reused nothing (1.8 s against 0.2 s), so Jarvis keeps it and gives the cache room instead:
`strata.conversation_cache_slots` and `strata.conversation_cache_min_tokens` ([configuration](configuration.md)).

The filters' rules carry the mark for a look-up of the terminal client
([ADR 0079](adr/0079-two-uses-the-web-is-refused-for.md)): one prefix for a first look and one for a second, for
each choice of filters that are on.

The web chat sends no mark. A turn that starts from the pinned prefix is never parked, so a pinned chat
read its whole history again on every turn, and each prompt it pinned stayed in the cache for good.
Unpinned, a chat is parked whole after each turn and comes back whole, and Strata evicts the least
recently used chat first. Measured 2026-12-08 with six chats taking turns beside the voice: later turns
reused 96% of their prompt (90% pinned, with short histories; the gap grows with the history), six chats
stayed parked (2.1 GiB) where pinned none did, and a new chat's first turn read the whole prompt (2.1 s
against 0.6 s pinned). Strata cannot be told to drop one conversation or to expire an idle one (its
[issue #7749](https://github.com/Niko1221/Strata/issues/7749)), so a per-chat time limit or a cap per user
is not possible yet: the budget and the slots bound the whole cache.

A request with a picture reuses nothing: the q4_lite engine reads its whole prompt (Strata logs
`strata_prefix ignored: the request has images`), and the first text request after it starts from an empty
context unless a parked copy comes back. A turn with a picture pays the whole prompt on each of its model
calls; the picture reader itself starts in about 0.5 s on the processor.
Strata's own tracker has it as [issue #5145](https://github.com/Niko1221/Strata/issues/5145): the Qwen3.6
engine drops the mark and keeps no checkpoints between requests, which its author calls a new feature, not
a small fix (still so in 0.2.17).
Probed on 2026-11-21: the engine reuses its cache only when a request continues the last prompt and what the
model wrote after it, token for token (the second call of a request reused about 2,150 tokens); two requests
that share the system prompt but differ after it reused 0. The engine has no raw `/v1/completions` endpoint
and ignores `continue_final_message` and `parallel_tool_calls`, so Jarvis cannot prepare the cache itself.
A second request that repeats the first one and its reply exactly and adds a new question also reused 0,
with the reply as written, with the empty think block written back into it, and with Qwen's
`preserve_thinking` and an empty `reasoning_content` (probed 2026-11-21). Keeping more history would not
help: the cache is reused only between calls within one request. llama.cpp gets reuse on such hybrid models from
saved checkpoints of the recurrent state (`--ctx-checkpoints`), so the fix belongs in the engine.

The local audit log records each completed model call's wall time in `model_call.seconds`.
When the server supplies them, the same event includes `prompt_tokens`, `completion_tokens`
and `reused_tokens`. Subtract reused tokens from prompt tokens to see how much of the prompt
the server had to read again. Older entries record wall time alone.

### Warm-up

What Jarvis gets ready ahead of a request, so the request does not wait for it:

- **The model** loads when `jarvisctl run` starts and on `jarvisctl resume`, and at the wake word when it is not in
  memory (after `jarvisctl unload` or the idle unload).
- **The prompt.** A model just loaded has read nothing, so the first request would read the whole system
  prompt and tool list: about 10,000 tokens by 2026-11-30 (2.0 to 4.3 s in Strata's log at about 6,000 tokens over
  four starts, 2026-11-23 to 2026-11-25; 5 to 8 s at today's size). After a load at start or on resume, Jarvis sends one call that starts like a request's first
  (the same prompt, tools and thinking effort), asks for one token and drops it. Strata keeps what it read
  (`strata_prefix`), so the first request reads only its own words. The audit log records the call as
  `prompt_primed`, with the seconds it took. A load at the wake word is not followed by one: the request
  that started it reads the prompt itself. When the instructions changed since the model last read them (a
  style or a note the owner set), the wake word's prewarm sends the same call while the request is being said
  (`VoiceAgent.prime_if_changed`), so the request reads only its own words.
- **The conversation** (#91). The remembered conversation is written differently from how the model read it
  in the request that made it (how a request was asked, the work left out), and the model's state can only
  be resumed from a checkpoint Strata took at the last turn marker of the previous prompt, so every spoken
  request read the whole remembered conversation again: the audit log, 2026-12-01 to 2026-12-02, had each
  owner request's first call reuse exactly the pinned prompt and tools (13,922 tokens) and read 600 to
  7,200 tokens anew, growing with the conversation (Strata reads 1,000 to 5,000 tokens in 1.5 s at the
  median, 5,000 or more in 5.8 s). At the microphone's wake word, after the prewarm, the model now reads
  the prompt, the tools and the conversation as the request will send them, one token asked for and
  dropped (`VoiceAgent.prime_conversation`, audited as `conversation_primed`), while the request is said; the
  checkpoint at their end leaves the request only its own words. The request's first model call waits for
  a read still under way; a plain command, which calls no model, does not. Nothing is read when a request
  runs (a wake word over Jarvis's speech), in PC audio, while paused, for a remote server or with no model
  in, nor when the model read this same start last and nothing since. `voice_timing` records `primed`
  and `first_read_tokens` to judge it. Not yet measured on Strata (it was stopped when this was built).
  These are the only times Jarvis generates without a request: once per load, once per change of the
  instructions, and once per microphone wake word; health checks still never generate.
  On 2026-11-28, an isolated Strata run with the routed voice prompt and fixture tools read 3,904
  prompt tokens in 3,342 ms to prime the model. Its first request reused 3,890 of 3,914 prompt tokens
  and read the remaining 24 in 197 ms. The test called the startup warm-up path with audio off.
- **The prompt on a step that may only answer.** After two model messages in a row with nothing but
  repeated calls, and on a request's last step, the
  model is made to call `no_action`, whose `reply` carries the answer, and the tool list stays in the
  request. Strata writes the tool list into the prompt, so a step sent with no tools had a prompt that no
  longer matched the one it had pinned and was read again: one such call in its
  log read 2,946 tokens. Any other call the model returns on that step is not run, and where `no_action`
  is refused the step is still sent without tools. A `no_action` without a `reply` gets one request for
  words, as an answer without words does, and `no_action` is never refused as a repeated call.
- **A call written as text.** A model can write a tool call into its words (`<tool_call>`,
  `<function=…>`) instead of making it, and the server then passes it on as text. Jarvis never speaks
  or shows that markup: the words before it are the reply, and with none the model is asked once to
  make the call or answer. Markup in a code span or block is the reply's own words.
- **The speech model.** Voxtype loads its model anew for every request, and with the file out of the
  system's file cache that load waits for the disk. Jarvis reads the file (the one `audio.transcribe_model`
  names, or the Whisper model Voxtype downloaded) into the cache when it starts and at each wake word, on a
  thread of its own while the request is being said. It first looks at 64 places in the file without
  waiting for the disk, so a file already in memory costs nothing (0.06 ms). Measured on 2026-11-25 on the
  reference machine, with a 2.2 GB Qwen3-ASR file on a SATA SSD and a 4.6 s request: transcription took 4.2 s
  with the file out of the cache and 0.6 to 0.7 s after the read. The read took 3.9 s, about as long as a
  request takes to say (median 3.3 s). On a day with little free memory the file was out of the cache for
  most requests (median transcription 5.5 s). The file is read 1 MiB at a time: read 2 MiB or more at a
  time, only half of it was still in the cache afterwards (Linux 7.2, ext4).
- **The voice** is loaded at start. Its first sentence is about 0.06 s slower than later ones, so nothing
  more is done for it.

## Speech to text: Voxtype

With `audio.speech_server` set, a Whisper server on another machine of yours transcribes and Voxtype does not,
so what follows applies without one; [speech-server.md](speech-server.md) has its setup and measurements.

Jarvis writes each request to a private temporary WAV file and runs `voxtype transcribe`, never the Voxtype
daemon and never your Voxtype config or recordings. Each run is
`voxtype -q -c <config dir>/voxtype.toml [--model M] [--engine E] [--initial-prompt HINT] transcribe FILE`.

- **Settings file:** Jarvis writes `voxtype.toml` in its own config folder at each start with `threads`
  (`audio.transcribe_threads`, default 8) and `context_window_optimization` (`audio.transcribe_short_window`,
  default on) under `[whisper]`, and `keep_failed_recordings = false` under `[audio]`, so Voxtype keeps no audio of a
  failed transcription from Jarvis's runs. For the `parakeet`, `cohere` and `gguf` engines a model given as a full
  path goes in that engine's own section (`[gguf] model = "…"`, plus the `architecture` the file's GGUF header
  names for `gguf`), where Voxtype reads it, and `--model` is left out. For `gguf` the section also takes
  `threads` (`audio.transcribe_threads`) and, when `audio.transcribe_backend` is set, `gguf_backend`. `jarvisctl speech-test` writes
  `voxtype-speech-test.toml` instead, so trying another engine never changes a running Jarvis's settings. `-q` (errors only) keeps Voxtype's log lines out of the transcript. Whisper pads every clip to a 30 s window, so without the short window a
  two-second request costs as much as a long one; with it a short command took 0.29 s instead of 1.66 s
  (commit `d29d73e`, measured with `small.en`). Whisper.cpp also uses only 4 threads unless told otherwise.
- **Model:** `audio.transcribe_model`, default `large-v3-turbo` (it was `small.en` when the measurements below were made); it must already be downloaded through Voxtype
  (`voxtype setup model`), and `jarvisctl doctor` checks that it is. In that same measurement `small.en` took
  0.29 s on a short command against 0.49 s for `base.en`, and was more accurate. Measured again on 2026-11-24
  with 60 synthetic requests (20 requests naming artists, places and controls, three Kokoro voices, a simulated
  room, noise at 15 dB SNR), CPU build of Voxtype 1.3.0, with the live hint: the share whose key words came
  through was 53/60 for `base.en` (median 0.17 s), 48/60 for `small.en` (0.45 s), 48/60 for `medium.en` (1.36 s)
  and 46/60 for `large-v3-turbo` (5.64 s); without the hint, 34, 42, 41 and 46. The misses were unusual
  spellings ("Tokyo Hotel", "Grey Days"), which the Spotify search matches anyway. A larger model is no more
  accurate here and several times slower, so the default stays; synthetic voices only rank the models, and the
  owner's own voice would settle it. Compared clip by clip, `base.en`'s lead with the hint is within chance (it
  alone got 7 right, `small.en` alone 2; p = 0.18), most of it rare names spelled as in the hint, and it repeated
  hint words four times; without the hint `small.en` heard better (9 against 1; p = 0.02). A hint of artist names
  only, without the actions, scored the same: 52/60 for `base.en` and 49/60 for `small.en`.
- **GPU build:** Voxtype's Vulkan build (`sudo voxtype setup gpu --enable`, a choice for the whole PC that
  Jarvis leaves to you) transcribed the same 4.6 s request with Qwen3-ASR 1.7B in 0.74 s against 1.77 s on
  the CPU build, with 0.35 s of CPU time against 7.8 s (2026-11-25, RX 7900 XT, model file in the cache, same
  transcript). It held about 3 GB of VRAM, only while it ran. A worker that keeps the model loaded would
  answer in 0.1 s but hold that VRAM all the time, and Voxtype's file transcription has no such mode.
- **English comparison on Vulkan (`whisper-large-v3-turbo` vs `Qwen3-ASR-1.7B-Q8_0`, 2026-12-06):** measured on
  Voxtype 1.3.2 (`voxtype-vulkan`, RX 7900 XT, `threads = 8`, `short_window = true`, `language = "en"`, no
  vocabulary hint, 1 untimed warmup per model) over 36 synthetic English clips (24 clean + 12 at 10 dB pink noise,
  169.4 s total audio, 359 words, synthesized with BlueTTS v3 `noa`/`adam` and Kokoro `af_heart`/`bm_george`):

  | Model | Disk | Warmup | Median / p90 latency | Total (36 clips) | Raw WER / CER | Exact match |
  |---|---|---|---|---|---|---|
  | `whisper-large-v3-turbo` (FP16 GGML) | 1.6 GB | 1.56 s | 1.10 s / 1.15 s | 35.0 s | 11.42% / 8.23% | 18/36 |
  | `Qwen3-ASR-1.7B-Q8_0` (GGUF) | 2.1 GB | 4.80 s | 1.50 s / 1.91 s | 58.3 s | 8.91% / 6.16% | 22/36 |

  Paired sign test on word errors: Whisper fewer on 2, Qwen fewer on 7, 27 ties (`p = 0.180`, within chance).
  Most raw WER misses were valid digit/contraction formatting (`30%` vs `thirty percent`, `Workspace 2` vs
  `workspace two`). Substantively, `whisper-large-v3-turbo` was ~36% faster at median (40% faster overall),
  handled `Reykjavik` under 10 dB noise better, and supports Hebrew + `--initial-prompt`, while duplicating the
  whole sentence on 2 of 6 `bluetts:adam` clean clips under `short_window = true`. Resource usage measured on a
  4.4 s clip with `whisper-large-v3-turbo` on Vulkan: `+2,001 MiB` (~2.0 GB) active VRAM delta (0 idle), `215 MiB`
  peak RSS, `0.43 s` CPU time over `0.90 s` wall time.
- **Short or full window, 2026-12-10:** the same 39 real requests, Voxtype on Vulkan, `large-v3-turbo`:
  cut to the clip, the window made Whisper say 7 of them twice or more ("What time is it? What time is it?")
  and misspell more names; the full window did not, at a mean 0.88 s against 0.81 s for the short one. On the CPU it is 1.5 s
  short against 6 to 12 s full. So a run on the card uses the full window (`voxtype-card.toml`) and one on the
  CPU the short window (`voxtype.toml`).
- **A full card, 2026-12-10:** `large-v3-turbo` takes 2.0 GiB of the card for each run. Five runs at once, more
  than the card had free beside the local model, took 1.5 to 2.9 s each and put the local model off the card
  for 1.6 s; alone, a run takes 0.78 s. On 2026-12-09 two requests took 9.6 and 7.4 s that way. A request whose
  model does not fit now runs on the CPU (`audio/cardroom.py`).
- **Hint:** when `audio.vocabulary_hint` is on, `--initial-prompt` carries Jarvis's name and up to
  `audio.hint_names` of your artist names, shortened, `Jarvis. Glass Harbor, Night Circuit.` Tool names are
  not in it: words such as "list dir" are not said, and priming for them only invites them.
  It always ends with a full stop: without it Whisper re-decoded short clips and took 1.8 s. A transcript that
  is only a run of the hint's own words is dropped.
- Whisper's stock phrases on silence ("thank you for watching") are ignored.
- **Languages:** for the GGUF engine Jarvis pins the language when one is configured, and Voxtype passes it on
  (`gguf.language`; transcribe.cpp starts Qwen3-ASR's answer with "language English"). It is a hint, not a
  limit. On 2026-12-03 (Voxtype 1.3.0, Qwen3-ASR 1.7B Q8_0 on the CPU, speech made with Kokoro), English
  pinned still gave French speech as "Effacez le contexte, s'il vous plaît." and Portuguese as Portuguese,
  and English read with a French accent as "Clé de contexte, please."; French pinned changed Portuguese
  speech into French words, so the pin does reach the model. Whisper's list is no limit either: with
  `["en", "he"]` and `large-v3-turbo`, French speech came out in French. A transcript in a language that is not
  configured is therefore checked by its words too (`audio.transcribe_languages` in
  [configuration.md](configuration.md)). Which engine knows which language, Hebrew included, is in
  [configuration.md](configuration.md#which-engine-hears-which-language).
- Licence: Voxtype is MIT (its Arch package), Whisper's code and weights are MIT (openai/whisper) and the
  `ggml-*.bin` conversions come from whisper.cpp, MIT; checked on 2026-11-21.

### Turning noise down first

With `audio.clean_speech` (on) and its model in place, the noise behind a recording is turned down before it is
transcribed, here or on the speech server, and half of the original is mixed back in
([ADR 0059](adr/0059-clean-speech-and-clone-voices.md)). Wrong words on 2026-12-10, with Whisper `large-v3` `q5_0`
and beam search on the speech server; the range holds 95 % of resamples over the speakers:

| Recordings | As recorded | Half cleaned (what Jarvis does) | Change | Cleaned only |
|---|---|---|---|---|
| read aloud, quiet (150) | 4.7 % | 4.4 % | -0.3 (-0.6 to 0.0) | 4.3 % |
| the same with a real room's noise, 5 dB under the speech | 7.7 % | 6.2 % | -1.5 (-2.7 to -0.7) | 7.3 % |
| the same, noise 3 dB over the speech | 16.4 % | 12.9 % | -3.5 (-5.4 to -1.9) | 15.0 % |
| the same with hum, hiss, clicks or a chord, 5 dB under | 7.3 % | 7.2 % | -0.1 (-0.7 to +0.5) | 7.7 % |
| recorded conversations in several English accents (370) | 14.1 % | 14.1 % | +0.1 (-0.4 to +0.2) | 14.1 % |
| sentences with invented names (60) | 9.1 % | 9.5 % | +0.4 (0.0 to +1.1) | 9.7 % |

So it helps where a room is noisy and changes next to nothing elsewhere. On 40 recordings without speech Whisper wrote
words as often as before (27 of them, 5 past Jarvis's own filter).
The room noise is what the cleaner itself took from real microphone recordings, which may favour it.

In the web chat this replaces the browser's own noise removal, which the page turns off (it keeps its echo removal).
Wrong words with noise 3 dB under the speech, from the quietest parts of real recordings for the room and from DEMAND for
the cafe and the bus; 150 readings a row, 100 through WebRTC's noise removal on 2026-12-10 and 50 through Chrome 159 and
the page's own microphone code on 2026-12-11:

| Noise | Browser's noise removal | Jarvis's instead |
|---|---|---|
| a real room | 14.1 % | 11.1 % |
| a cafe | 12.0 % | 11.1 % |
| a bus | 5.0 % | 4.9 % |
| quiet | 4.3 % | 4.6 % |

Only the room's gain showed on both days (-3.1 and -2.8 points); the cafe's came from the second alone. Both removals
one after the other were no better than Jarvis's alone. In Chrome the wake word was heard 222 times of 240 without
the browser's removal and 211 with it, with two false wakes each in 42 minutes; those recordings are wakes the voice
service had heard without it, which favours that side. While the page spoke a reply,
Chrome's echo removal took it out completely either way, and the wake word was heard 53 times of 120 without the
browser's noise removal and 42 with it, with no false wakes. Phones, Firefox and Safari were not measured.

- `clean/mossformer2_se_48k.onnx` under `data_dir` (227 MB), from `uv run tools/get_speech_tools.py --only clean`.
  It is MossFormer2_SE_48K of ClearerVoice-Studio (`alibabasglab/MossFormer2_SE_48K`, Apache-2.0 on its model card, checked
  2026-12-10), turned into ONNX by `tools/export_speech_models.py`, which checks that both answer the same.
- Cost on the reference machine: 0.25 s for 2 s of speech, 0.5 s for 5 s and 0.8 s for 10 s, on four CPU threads;
  0.4 GB of memory, and 1.3 s more at start. Idle it uses no processor.

## Voices

`audio.voice` picks the voice. Both voices run on the CPU; Kokoro uses at most 8 threads and never spin-waits.
Jarvis synthesizes one sentence at a time while the one before plays, and cuts the silence before the first
word to 0.03 s and after each sentence to 0.2 s. Measured on 2026-11-21 with `bm_fable` (not the default): a short reply takes
0.3 to 0.4 s, a first sentence 0.2 to 0.4 s, four sentences 1.4 s. While Strata writes, a two-sentence chunk
took 1.11 s instead of 0.63 s, and Strata wrote 41 tokens/s instead of 45.7. Before each sentence plays, a
second copy of the wake model checks it (6 to 33 ms), so a sentence that would trigger the wake word cannot be
spoken over while it plays and for a second after (`GUARD_TAIL_S`, the player's buffer and the wake model's lag);
the sentences before and after it can.

### Kokoro (default, `kokoro:<name>`)

- Kokoro-82M on ONNX Runtime, 24 kHz output. Jarvis's own `packages/jarvis-host/src/jarvis_host/kokoro.py` runs it; the default voice is
  `bm_george` (a name starting with `b` uses British English phonemes, otherwise American).
- Files, under `<data_dir>/voices/kokoro/`: `kokoro-v1.0.onnx` and `voices-v1.0.bin` from the kokoro-onnx
  `model-files-v1.1` release. `uv run tools/get_models.py` fetches them and verifies their size and SHA-256.
  `jarvisctl doctor` identifies the release by hash.
- Phonemes come from espeak-ng, whose library and data ship inside the `piper-tts` wheel, so the Piper package
  is installed and imported even when you use Kokoro. Raw espeak symbols are what the kokoro-onnx package feeds
  too. Kokoro was trained on the symbols of misaki, which rewrites espeak's (for example `eɪ` to `A`, `aɪ` to
  `I`, `tʃ` to `ʧ`, `r` to `ɹ`); `audio.kokoro_phoneme_map` applies that table (misaki 0.9.4, `EspeakFallback`,
  Apache-2.0), off by default until it is heard to help. Over about 2,200 words of these docs the table loses
  no symbol to the model's vocabulary; whether it sounds better is not yet heard.
- Other languages: the espeak-ng data in the `piper-tts` wheel reads every language Kokoro was trained on, so
  no voice file is added for them, and the speaking voice keeps its own style (an RVC voice converts it after).
  `set_persona`'s `language` picks Spanish, French, Italian, Brazilian Portuguese, Hindi, Japanese or Mandarin
  for Latin text; Han characters are read as Mandarin (Japanese with kana or when chosen), kana as Japanese and
  Devanagari as Hindi whatever is chosen, never as English espeak's "Chinese letter" (`packages/jarvis/src/jarvis/speechlang.py`).
  espeak's Mandarin tone digits become Kokoro's tone arrows, and Japanese kanji are written in kana first with
  pykakasi, as espeak reads only kana. The accent is the voice's own; how natural each language sounds is not
  yet heard.
- Licence: Apache-2.0 for the Kokoro-82M v1.0 weights and voices, rechecked against the
  [model card](https://huggingface.co/hexgrad/Kokoro-82M) on 2026-11-21. The card says it was trained only on
  public-domain audio, audio under permissive licences (Apache, MIT and the like) and synthetic audio from
  closed TTS models; two of its datasets are CC BY: Koniwa `tnc` (CC BY 3.0) and SIWIS (CC BY 4.0). The ONNX
  export and `voices-v1.0.bin` come from [kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx), MIT. Jarvis
  ships none of these files.
- Time to first audio, measured on 2026-11-21 on the reference machine (Ryzen 7 9800X3D, desktop load about 2.5): one
  first sentence of a typical reply (one to nine words) took a median 0.24 s to synthesize and trim, 0.28 s at
  the 90th percentile and 0.30 s at most, over 23 sentences, with `bm_george` and with `bm_fable` alike. The first
  sentence after loading the voice took 0.40 s with the files in the page cache and 0.96 s from cold. Opening
  the player and the 0.03 s of kept silence come on top; the time from the end of the owner's speech to the
  first word is in [ADR 0008](adr/0008-speak-while-writing-and-barge-in.md).

### BlueTTS v3 (`bluetts:<name>`)

- BlueTTS v3 (`notmax123/BlueV3-onnx`) on ONNX Runtime, 44.1 kHz output, for Hebrew and multilingual
  speech (`packages/jarvis-host/src/jarvis_host/bluetts.py`). Runs directly on `onnxruntime` and `numpy` with no `blue-onnx`
  dependency. Hebrew text is phonemized lazily on first Hebrew utterance with RenikudPlus
  (`notmax123/RenikudPlus`, `model_int8.onnx`, 312 MB) via the vendored MIT `packages/jarvis-host/src/jarvis_host/vendor/renikud_onnx.py`;
  English, Spanish, German and Italian use `piper-tts`'s `espeak-ng`, including inline Latin runs
  inside Hebrew sentences.
- Files under `<data_dir>/voices/bluetts/`: `duration_predictor_style.onnx` (1.5 MB),
  `text_encoder.onnx` (28 MB), `vector_estimator.int8.onnx` (66 MB; if an FP32 `vector_estimator.onnx`
  is placed alongside it, `BlueTTS` automatically prefers it), `vocoder.onnx` (101 MB),
  `stats.npz`, `uncond.npz`, `vocab.json`, `tts.json`, `renikud_int8.onnx` (312 MB), and voice JSONs
  under `voices/<name>.json` (0.29 MB each). `jarvisctl doctor` verifies the five ONNX files against the
  sha256 pins in `packages/jarvis-host/src/jarvis_host/models.py`.
- Licences (checked 2026-12-06 against `notmax123/BlueV3-onnx/LICENSES.md` and `notmax123/RenikudPlus`):
  MIT for `duration_predictor_style.onnx`, `text_encoder.onnx`, `vector_estimator.int8.onnx` and
  `renikud_onnx.py`; **BigScience OpenRAIL-M** for `vocoder.onnx` (fine-tuned from
  `Supertone/supertonic-3`, carries use-based restrictions); **Apache-2.0** for `renikud_int8.onnx`;
  **CC-BY-4.0** for the 15 voice JSONs (LibriTTS-R speaker styles). Jarvis ships none of the model files.
- Measured on 2026-12-06 on the reference machine (CPU, `onnxruntime` 1.32.0, `session_options()`
  non-spinning, over the six lines of `tools/voice_loudness.py`, 22–25 s of speech): cold load 0.48 s
  (0.25 s TTS + 0.23 s RenikudPlus), English 647–688 ms (**32.5–34.3× real-time**, vs Kokoro
  `af_heart` 1,691 ms / 14.2×), Hebrew including G2P 906–952 ms (**26.0–27.4× real-time**). Voices
  carry per-voice `gain_db` (-5.5 to -9.2 dB) in `packages/jarvis-host/src/jarvis_host/voices.py` to match Kokoro's -22.04 dBFS
  level. On 2026-12-13, fixing English RP IPA normalization (diphthong guard on happy-vowel `ɪ → i`,
  `ɐ → ə`, splitting English `-ts` affricates) and adding 6 ms raised-cosine chunk fades lifted a
  cloned British voice on 6 unseen sentences to **4.274 UTMOS** (min `4.17`), `8.08 dB` HNR, at
  `163 ms/sentence` (`30.6× RT`).

### Pocket TTS (`pockettts:<name>`)

- Kyutai Pocket TTS (`english_2026-04`, 100M Flow-LM + Mimi 24 kHz codec, exported to ONNX in
  `KevinAHM/pocket-tts-onnx`, pinned at `58a6d00cf13d239b6748cb0769f35c580a8f606c`) for smooth,
  zero-shot English cloned voices on CPU (`packages/jarvis-host/src/jarvis_host/pockettts.py`,
  [ADR 0060](adr/0060-pockettts-local-voices.md)). Runs directly on `onnxruntime`, `numpy` and
  Python's standard library (pure-Python SentencePiece Unigram Viterbi tokenizer, zero PyTorch or
  `sentencepiece` native dependency). Speaks English only; Hebrew and other languages fall back
  automatically through `voicefallback.py` to `audio.fallback_voice` or a gender-matched BlueTTS
  or Kokoro voice.
- Pocket keeps decimals and abbreviations together, expands numeric percent signs and leaves room for
  the last consonant. It trims excess padding around each chunk while keeping pauses within it.
  The prompt sets the pace. The speed control currently has no effect on Pocket.
  [Optional voice tuning](playbook/voice-cloning.md#match-tone-and-shorten-long-pauses)
  saves a broad equalization curve and an optional pause limit with a new archive. The host,
  web playback, sample export and evaluation apply the same settings. Output stays at 24 kHz.
- A local check on 2026-12-15 used ONNX Runtime 1.32.0 on CPU, mixed precision, temperature 0.50
  and six steps. On 25 English inputs at three seeds each, mean leading silence in the rendered
  audio fell from 553 to 61 ms. Four renders previously ended with energy above −42 dBFS in
  the last 30 ms. None did after the change. Mean UTMOS moved from 4.337 to 4.323.
  The results describe one local voice. Device playback and synthesis latency are separate.
- Files under `<data_dir>/voices/pockettts/` (213 MB total, fetched by
  `uv run tools/get_speech_tools.py --only pockettts` with pinned sizes and sha256 digests):
  `bundle.json` (24 KB), `bos_before_voice.npy` (4 KB), `tokenizer.model` (59 KB),
  `text_conditioner.onnx` (16 MB), `flow_lm_main_int8.onnx` (76 MB), `flow_lm_flow.onnx` (39 MB),
  `mimi_decoder.onnx` (41 MB), and `mimi_encoder.onnx` (40 MB, used only during cloning).
  `jarvisctl doctor` verifies the five ONNX files against `packages/jarvis-host/src/jarvis_host/models.py`. Local cloned voices
  live as compact `float16` `.npz` files (about 0.3 MB each) registered under
  `[audio.pockettts.voices.<name>]`.
- Licence (checked 2026-12-13 against `KevinAHM/pocket-tts-onnx/onnx/LICENSE`): **CC-BY-4.0** for
  all weights and tokenizer assets (compatible with GPL-3.0-or-later). Jarvis ships none of the files.
- Measured on 2026-12-13 on the reference machine (Ryzen 7 9800X3D CPU, ONNX Runtime, mixed precision
  `flow_lm_main_int8` + FP32 flow head & Mimi decoder, `temperature=0.50`, `lsd_steps=6`, 6 unseen
  English sentences / 74 words): cold bundle load `165 ms`, voice KV prefill `117 ms` (112 frames),
  `529–732 ms/sentence` (**6.6–6.9× real-time**), **4.19–4.39 UTMOS** (min `4.11–4.33`),
  **10.0–10.4 dB HNR** (smoother harmonic clarity than BlueTTS's `8.1 dB`), and **0/74 wrong words**
  (`0.0%` WER). Increasing `lsd_steps` from `4` to `6` added `28 ms/sentence` while lifting worst-take
  UTMOS from `3.79` to `4.11` and independent `ECAPA512` likeness from `0.604` to `0.647`.

#### Cloning a voice

`uv run python tools/voice_clone.py build NAME FILES` makes a BlueTTS voice from 16-bit WAV recordings, `say NAME
TEXT --out FILE` speaks with it, and `eval NAME FILES` scores it on one take per sentence. `build` also takes
`--split` to cut long recordings on pauses, `--accent` (`us`, `gb` or an espeak voice such as `en-gb-x-rp`),
`--rounds`, `--stages` (`1` manifold CMA-ES, `2` adding 50-token and cadence refinement), `--check-words` (to
reject a fitted voice that mispronounces more words), `--steps`, `--cfg`, `--cfg-schedule` (for example
`2.0,3.6`), `--sway` and `--speed-scale`, and records a loudness trim (`gain_db`) in the voice file. See
[voice-cloning.md](playbook/voice-cloning.md) for the full workflow and benchmark methodology. `build` never writes
over a voice of the same name. Only the
maintainer's tool makes voices; an owner can list local BlueTTS voice files under
`[audio.bluetts.voices.<name>]` in `config.toml` so Jarvis and the web chat can use them
([ADR 0059](adr/0059-clean-speech-and-clone-voices.md)). Clone only a person who agreed. The vocoder's
licence (OpenRAIL-M) forbids impersonating anyone without their consent and passing generated speech off as real.

- Nothing is trained. BlueV3's reference encoder reads `144` compressed frames (`10.03 s`; `129` for `style_ttl`,
  `144` for `style_dp`) at `-20 dBFS` with `15 ms` cosine splice fades and natural pauses kept intact, averaging
  `36` random mixes of consensus-filtered recordings (encoder plus `CAM++` and `ResNet34`). 10 to 30 s of quiet
  speech recorded at 44.1 or 48 kHz is the best start.
- `--best` ranks recordings by speech quality, background cleanliness, naturalness, speaker centrality and
  duration, then compares shares on development sentences. Clips from the same source file stay together.
  Use separate recordings for `eval`, which uses eight different lines and applies the saved gain.
- `--fit` runs batched two-stage CMA-ES with thread-parallel judges over an orthonormalized on-manifold basis
  (clean mixes, pitch/formant/EQ/loudness perturbations passed through the reference encoder, and orthogonalized
  stock voices) optimizing balanced `CAM++`/`ResNet34` similarity, `UTMOS` mean and floor, `DNSMOS`, `F0` pitch
  and expressiveness (`F0 IQR`), `HNR` and spectral match across shared bands up to 14 kHz, followed by 50-token gain and 8D
  `style_dp` cadence refinement. The independent referee (`ecapa512.onnx`) and held-out clips decide whether the
  fitted voice is kept. On a strictly held-out 12-unseen-sentence × 3-seed benchmark (2026-12-13, Ryzen 7 9800X3D
  CPU), this raised independent `ECAPA512` similarity from `0.806` to `0.864` (per-utterance `0.750 → 0.800`),
  `UTMOS` from `3.84` (min `3.38`) to `4.11` (min `3.59–3.80`), pitch accuracy from `-1.88 st` to `-0.91 st`,
  and pitch expressiveness (`F0 IQR`) from `4.02 st` to `4.73 st`, at `134–181 ms/sentence` (`22–28×` real-time).
- `say` speaks a sentence 12 times, has Jarvis's speech to text listen, and keeps the closest take among those with the fewest word errors.
- Files, fetched by `uv run tools/get_speech_tools.py` into `data_dir` with a pinned size and sha256 each:
  `voices/bluetts/reference_encoder.onnx` (136 MB, MIT, `notmax123/BlueV3-onnx`) and, in `voices/cloning/`,
  `campplus.onnx` (28 MB, Apache-2.0, `FunAudioLLM/CosyVoice2-0.5B`), `resnet34.onnx` and `ecapa512.onnx` (27 and
  25 MB, CC-BY-4.0, WeSpeaker), `dnsmos.onnx` (1 MB, CC-BY-4.0, `microsoft/DNS-Challenge`) and `utmos.onnx` (412 MB, made
  from the MIT checkpoint of `tarepan/SpeechMOS`). Licences checked 2026-12-10 on each model card or repository.
  A made voice goes to `voices/cloned/`, readable only by you.

### Piper (any other `audio.voice` value)

- `piper-tts` 1.9.2 (OHF-Voice/piper1-gpl). Put a voice at `<data_dir>/voices/<name>.onnx` with
  `<name>.onnx.json` beside it and set `audio.voice = "<name>"`. `audio.speech_speed` sets Piper's length
  scale (the voice's own scale divided by the speed).
- Licence: `piper-tts` is GPL-3.0-or-later (package metadata). Each Piper voice has its own licence: check
  its model card before using it; Jarvis ships none. Checked 2026-11-22 for `en_GB-alan-medium`: its card
  names the dataset `MycroftAI/mimic3-voices` `en_UK/apope_low`, whose LICENSE reads "Copyright 2022 Mycroft
  AI / All Rights Reserved" while the repository's root LICENSE is CC BY-SA 4.0, so that voice's terms are
  unclear. Because Jarvis imports `piper-tts` for both voices, Jarvis is published under GPL-3.0-or-later
  (`docs/adr/0006-gpl-licence.md`).

### RVC voice conversion

RVC converts speech from Kokoro or Piper. The voice service keeps the selected RVC model in
one local worker and reuses it across sentences. If conversion fails, Jarvis plays the sentence
in the base voice and tries to reload the model after a short delay.

1. Set up [RVC WebUI's Python 3.12 environment][rvc-setup] in a separate checkout. Use the linked
   revision or one with the same [inference interface][rvc-cli]. Make FFmpeg available on the
   voice service's PATH. Put HuBERT's `config.json`, `preprocessor_config.json` and weights in the
   checkout's `assets/hubert_base/`. RMVPE also needs `assets/rmvpe/rmvpe.pt`.
2. Choose an RVC v1 or v2 inference checkpoint and, optionally, its matching added retrieval
   index. The worker requests PyTorch's weights-only loading mode. Use a trusted RVC checkout,
   interpreter and model files, and only use voices you have permission to use.
3. Add a name and the absolute paths to [your config](configuration.md#rvc).

   ```toml
   [audio.rvc]
   directory = "/path/to/RVC-WebUI"

   [audio.rvc.voices.example]
   model = "/path/to/example.pth"
   index = "/path/to/added_example.index"
   base = "kokoro:am_michael"
   about = "A low speaking voice"
   ```

4. Run `jarvisctl voice` to see the entry. Run `jarvisctl voice rvc:example` to select it and
   `jarvisctl doctor` to check its runtime and files. The voice service can switch to it by
   spoken request once it has loaded the catalogue. Select a Kokoro voice to stop conversion.

If you tried the earlier RVC configuration from the feature branch, move `model`, `index`,
`index_rate`, `pitch` and `speaker_id` into a named voice table. Set `base` to your previous
`audio.voice`, then select the named entry.

RVC WebUI is [MIT-licensed][rvc-license]. Models and indexes have their own terms. Jarvis ships
no RVC files and the worker runs locally.

[rvc-setup]: https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI/blob/81eed5e8f68b6bed1789f682fe78cdd324495afc/docs/en/README.en.md
[rvc-cli]: https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI/blob/81eed5e8f68b6bed1789f682fe78cdd324495afc/docs/en/cli.md#offline-inference-cli
[rvc-license]: https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI/blob/81eed5e8f68b6bed1789f682fe78cdd324495afc/LICENSE

## Singing

The `sing` tool ([configuration.md](configuration.md#sing-how-jarvis-sings)) has two singers. Nobody but the
owner listens to Jarvis's sound, so both were judged by measurement on 2026-11-26: the pitch Praat tracks in each
note against the note asked for, each song's length against the score's, and the words `voxtype transcribe`
(Qwen3-ASR 1.7B) heard in the song. How natural either sounds is the owner's to judge.

### The speaking voice (`engine = "speech"`)

- Kokoro says the words (its `duration` output gives how long each phoneme lasts, 600 samples a step) and
  Praat's overlap-add, through `praat-parselmouth` 0.4.7 (GPL-3.0-or-later, Praat 6.1.38 inside), stretches
  each vowel to its note and sets its pitch. No model file of its own: it uses the Kokoro files above.
- Measured on four Kokoro voices (`bm_george`, `af_heart`, `bf_emma`, `am_michael`) and two public-domain
  tunes of 12 and 14 notes: 103 of 104 notes within a semitone of the note asked for (the one miss, on
  `am_michael`, a short note on a creaky vowel), and every song exactly its score's length. An 8.5 s song took 0.4 to 0.5 s on the
  CPU. Its vowels are stretched up to 20 times, so expect a buzzy, synthetic sound.
- Kokoro's sounds come about 20 ms before its durations say, it counts the silence after its last word into
  its last sound, and a word said last falls in pitch and often creaks: the singer reads where each vowel is
  clearly voiced, sings one more word after the phrase and drops it, and pads Praat's input, whose output is
  at most three times its input's length.

### SoulX-Singer (`engine = "soulx"`, or `auto` once installed)

- [SoulX-Singer](https://huggingface.co/Soul-AILab/SoulX-Singer) (Soul AI Lab), a singing-voice model that
  sings a score in the voice of a reference clip, run by [audio.cpp](https://github.com/0xShug0/audio.cpp)'s
  `audiocpp_cli` on the GPU through Vulkan, one process per song. The reference is the same song sung first by
  the speaking voice, so Jarvis ships no recording and sings in its own voice.
- Files, under `<data_dir>/sing/`: `soulx-singer-q8_0.gguf` (1,173,681,632 bytes, from
  `audio-cpp/SoulX-Singer-GGUF` at revision `ded36295f789661e590e4bf6ad49a25470cf830d`) with that repository's
  `LICENSE`, `LICENSE.amphion` and `NOTICE`, and `audiocpp/` holding `audiocpp_cli`, its `libggml*` libraries and
  its `LICENSE`, from the audio.cpp v0.9.6 release `audio-v0.9.6-bin-ubuntu-x64-vulkan-portable.tar.gz`
  (93,520,711 bytes, sha256 `9effac5d…be361`). `uv run tools/get_singer.py` downloads them, checks each against
  its size and sha256, and keeps only those files; Jarvis never downloads anything when it sings. A file already there
  with the right sha256 is not downloaded again, so the script can be run again to complete an install. Any other
file or link in the way is never replaced or deleted: the script names it and stops, for you to move it. The runner's
  files are unpacked to a new folder and checked against the 23 pinned files of the bundle (`SOULX_RUNNER` in
  `packages/jarvis-host/src/jarvis_host/models.py`, each read from the archive) before they replace the old folder. Before every song,
  and in `jarvisctl doctor`, the bundle is checked again (regular files, no links, each size and sha256, the runner
  executable) and the model's size; a bundle that fails sings with the speaking voice. `jarvisctl doctor` also
  hashes the model.
- Licence: Apache-2.0 for the SoulX-Singer weights (model card and the GGUF repository's `LICENSE`, read
  2026-11-26), with the flow-matching part MIT (Amphion, `LICENSE.amphion`); audio.cpp is Apache-2.0 (its
  `LICENSE`). Both run as separate programs Jarvis starts; Jarvis ships none of their files. The paper says
  only that the 42,000 hours of training singing came from separated songs; their sources and rights are not
  named.
- Measured on the RX 7900 XT: a 7.8 s song took 2.8 s from the score to the sound, the speaking-voice
  reference and the model's load included; all 11 notes landed within 0.1 semitone, and the transcriber heard
  "Far away the river runs, it down to the sea" for "far away the river runs down to the sea". On the CPU it
  is about five times slower than the song, so Jarvis runs it on the GPU only. VRAM beside a game and a
  game's frame time while it runs are not measured.
- audio.cpp v0.9.6 was 12 days old when pinned (released 2026-11-14), under the two weeks this project
  usually waits; it is the version measured here.

## Wake word and end of speech

`uv run tools/get_models.py` fetches and verifies the default wake word from the LiveKit 2.1.3 release
and Silero VAD from v6.2.3. It leaves a file at the destination untouched if it differs from the
pin. Run it again to continue an interrupted download, or check the installed files with
`jarvisctl doctor`.

- **Wake word:** the LiveKit `hey_jarvis` model, run by `livekit-wakeword` 2.1.4 on CPU, at
  `<data_dir>/wake/hey_jarvis.onnx`. Threshold: `audio.wake_threshold`, or its own in
  `audio.wake_thresholds`. Licence: Apache-2.0 for the code (package metadata) and the weights (the wheel's
  `NOTICE`); the file is pinned to release 2.1.3 in `models.py`.
- **More wake phrases (optional):** any model `livekit-wakeword train` makes (2.x, standard type), put at
  `<data_dir>/wake/<name>.onnx` and named in `audio.wake_words` (`jarvisctl wake --words`). The default list
  also names `yo_jarvis`, which you train yourself: Jarvis ships no trained phrase, and the doctor notes it
  as missing until you do or take it off the list. Training needs a CUDA GPU or an Apple silicon Mac and a
  LiveKit Cloud project for the generated speech; a model you trained matches no pinned release, so the
  doctor only shows its digest. Detection stays local and needs no account.
  Measured 2026-11-22 for models trained with `livekit-wakeword` 2.1.3 (`setup --wakeword "<phrase>" --plan
  build --eval`, `train --type standard`, `eval --json`), against the pinned `hey_jarvis` release, as the
  [wake training playbook](playbook/wake-training.md) says. Two measurements:

  **The trainer's reduced test set** (without its gated ESC-50 and GTZAN sets, so music and everyday sounds are
  not in it): 500 spoken phrases and 796 other clips, about 1.01 hours, of which 500 are similar-sounding
  phrases. These rates rest on about an hour: no false wake there still allows about 3 an hour.

  | Model | Recall at 0.5 | False wakes at 0.5 | Similar phrases that woke it at 0.5 |
  |---|---|---|---|
  | `hey_jarvis` (pinned release) | 92.4 % | 0 in 1.01 h | 20.6 % |
  | `hey_jarvis` (retrained) | 92.6 % | 0 in 1.01 h | 18.6 % |
  | `yo_jarvis` | 94.8 % | 0 in 1.01 h | 14.4 % |
  | `jarvis` (bare word) | 96.0 % | 5 in 1.01 h | 3.0 % |

  **`tools/wake_bench.py`**: 3,595 clips from 55 local Kokoro and Piper voices (none of them LiveKit's), each
  clean, quiet, under TV and music at 10, 5 and 0 dB SNR, with room echo and far away; 24 hours of real media
  (10 h TV and YouTube, 4 h music, 10 h parliament speeches); and replays of that media through the models
  together as Jarvis listens (every model reset after a wake, then 4 s not heard). Recall is on the model's own
  phrase; the interval is 95 %.

  | Model, threshold | Clean | 5 dB SNR | 0 dB SNR | Far | False wakes on the media, model alone |
  |---|---|---|---|---|---|
  | `hey_jarvis` (pinned), 0.5 | 96.5 % | 91.2 % | 81.2 % | 97.9 % | 2.83 an hour (68 in 24 h; 2.20 to 3.59) |
  | `hey_jarvis` (retrained), 0.5 | 95.9 % | 90.3 % | 78.6 % | 96.8 % | 1.33 an hour (32 in 24 h; 0.91 to 1.88) |
  | `yo_jarvis`, 0.5 | 100 % | 97.9 % | 91.5 % | 100 % | 4.46 an hour (107 in 24 h; 3.65 to 5.39) |
  | `jarvis` (bare word), 0.85 | 81.5 % | 69.1 % | 46.8 % | 77.7 % | 0.08 an hour (2 in 24 h; 0.01 to 0.30) |

  The retrained `hey_jarvis` hears fewer of the same clips than the pinned one under noise (2.7 points fewer
  at 10 dB SNR, McNemar p = 0.004; 2.6 at 0 dB, p = 0.021), so the pinned release stays. Together as Jarvis
  listens, the pinned `hey_jarvis` at 0.5 woke 2.75 times an hour on the media (66 in 24 h) (5.25 on music, 4.4 on TV, 0.1
  on speeches); adding `yo_jarvis` at 0.5 raised that to 6.46 an hour (155 in 24 h). A threshold picked on one
  half of the media for at most 0.5 false wakes an hour, and checked on the other half: 0.68 for the pinned
  `hey_jarvis` (2 in 12 h, recall 93.8 % clean, 75.8 % at 5 dB SNR) and 0.76 for `yo_jarvis` (2 in 12 h,
  recall 100 % clean, 90.8 % at 5 dB SNR). Replayed at those thresholds, the pinned `hey_jarvis` at 0.68 woke 0.25
  times an hour (6 in 24 h); with `yo_jarvis` at 0.76 beside it, 0.54 an hour (13 in 24 h); and `yo_jarvis` at
  0.76 beside the pinned model at 0.5 added 0.21 an hour (71 against 66 in 24 h). The bare `jarvis` model also woke on "Jervis" (98 % of voices), "Pass
  me a jar of this" (85 %), "Java" (60 %) and "Service" (53 %), so it is not on. No model woke on Jarvis's own
  replies. The trainer's own `eval --media` on the same media agrees with the benchmark for every model: 2.833
  false wakes an hour for the pinned `hey_jarvis`, 1.333 for the retrained one and 4.458 for `yo_jarvis` at
  0.5, and 0.083 for the bare `jarvis` at 0.85. These are synthetic voices and recorded media, not your room: the playbook's desk
  test comes before a default changes.
- **Azure wake word (optional, `audio.wake_engine = "azure"`):** your own Azure custom keyword `.table`
  model, heard by `packages/jarvis-host/src/jarvis_host/azure_wake_helper.py` (MIT) with Microsoft's Speech SDK
  (`azure-cognitiveservices-speech` 1.53.1, Microsoft Software License Terms: closed source, not
  GPL-compatible, telemetry). The SDK is not a Jarvis dependency: it lives in its own environment, and the
  helper runs in a separate process with no network ([ADR 0010](adr/0010-azure-keyword-wake-word.md)).
  Measured with Microsoft's sample model: about 51 MiB and 2.4 % of one core while listening, and a keyword
  heard 0.3 to 0.6 s after the word ended. The `.table` model is your own, trained under Microsoft's terms for the Speech service, and is never
  shipped with Jarvis. Setup: [configuration.md](configuration.md#azure-wake-word).
- **End of speech:** Silero VAD 6.2.3 at `<data_dir>/vad/silero_vad.onnx`, MIT as pinned in `models.py`; not
  rechecked upstream. Threshold and timings: `audio.vad_threshold`, `vad_neg_threshold` (speech goes on
  above it once started; default `vad_threshold` less 0.15, as Silero's own segmenter does),
  `no_speech_timeout_s`, `end_silence_s`, `max_utterance_s`. The defaults for the margin and for the 0.15 s of
  speech a request after the wake word needs were reasoned from the code, not tuned on a voice (2026-11-22):
  the margin is Silero's own (`threshold - 0.15`), and with 1.0 s of silence needed to end a request it only
  keeps a breath or a soft syllable from counting as silence; 0.15 s is two 80 ms frames (a click is one frame), and less than the 0.3 s asked of a follow-up because
  saying the wake word already shows intent, so a short command such as "stop" still gets through. Silero's own
  250 ms minimum is for cutting speech out of noise with no wake word. Tuning them on your voice is still to do;
  see [configuration.md](configuration.md).
- Jarvis has no downloader yet: place the four files above (wake, VAD and the two Kokoro files) under
  `data_dir` yourself. `jarvisctl doctor` names any that are missing.

### Speaking over Jarvis

Jarvis's own voice in the microphone lowers the score of a wake word said over it, so while it speaks a
wake word needs at most `audio.barge_in_threshold` (0.5). Measured on 2026-11-24 with the owner's
`yo_jarvis` model: 330 synthetic "Yo Jarvis" clips of the wake benchmark (55 voices), each through a
simulated room, mixed over Jarvis's reply speech (`bm_george`, its own simulated room). With its voice as
loud as the wake word, recall was 71.2 % at 0.76 and 94.5 % at 0.5; 3 dB quieter than its voice, 51.8 % and
84.2 %; 6 dB quieter, 33.6 % and 69.1 %. Alone, the clips woke it 99.4 % of the time at 0.76. Its speech
alone never scored above 0.052. The full table and the choice are in
[ADR 0012](adr/0012-lower-wake-score-while-speaking.md).

## Optional coding tools

[REA](configuration.md#rea) uses `rea-agents` 7.1.0 (MIT) with Node.js.
The local install omits the optional Frida bindings.

## Python dependencies

| Package | Version | Licence (package metadata) |
|---|---|---|
| h2 (HTTP/2) | 4.4.1 | MIT |
| httpcore (used directly by the web guard) | 1.0.9 | BSD-3-Clause |
| httpx | 0.29.0 | BSD-3-Clause |
| livekit-wakeword | 2.1.4 | Apache-2.0 |
| numpy | 2.5.5 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 |
| onnxruntime | 1.32.0 | MIT |
| pillow (checks and shrinks pictures for the model) | 13.0.0 | MIT-CMU |
| piper-tts | 1.9.2 | GPL-3.0-or-later |
| praat-parselmouth (Praat, for singing with the speaking voice) | 0.4.7 | GPL-3.0-or-later |
| prompt-toolkit (inline composer, autocomplete, history, keybindings in `jarvis`) | 3.0.53 | BSD-3-Clause |
| pydantic | 2.14.4 | MIT |
| pykakasi (Japanese kanji as kana, for speaking Japanese; host only) | 2.3.0 | GPL-3.0-or-later |
| rich (inline Markdown, diffs, and live rendering in `jarvis`) | 15.0.0 | MIT |
| sounddevice (cross-platform microphone capture and playback in `jarvis`) | 0.5.6 | MIT |
| tomlkit (saves a setting into `config.toml` without touching the rest) | 0.15.3 | MIT |
| lxml (local Word and Excel XML, already used by trafilatura) | 6.1.3 | BSD-3-Clause |
| pypdf (local PDF forms, no extra runtime dependencies) | 7.4.0 | BSD-3-Clause |
| trafilatura (the main text of a web page) | 2.4.0 | Apache-2.0 |

What prompt-toolkit pulls in: wcwidth 0.9.6 (MIT). Its LICENSE in dist-info is the three-clause BSD text.

What rich pulls in: markdown-it-py 4.3.0 (MIT), mdurl 0.1.2 (MIT), and pygments 2.21.0 (BSD-2-Clause).

What sounddevice pulls in: cffi 2.1.1 (MIT) and pycparser 3.12 (BSD-3-Clause). It uses PortAudio when available on the machine and degrades cleanly when absent.

pykakasi pulls in jaconv 0.5.0 (MIT, read from its LICENSE; its metadata names none) and deprecated 3.0.1 (MIT)
with wrapt 2.5.2 (BSD-2-Clause). It is imported only when Jarvis first speaks Japanese.

tomlkit has no dependencies of its own. praat-parselmouth needs only numpy, and is imported only when Jarvis
first sings.

What trafilatura pulls in: lxml 6.1.3 and lxml-html-clean 0.4.6 (BSD-3-Clause), jusText 3.0.2 (BSD-2-Clause,
read from its LICENSE), courlan 1.5.0, htmldate 1.11.0 and tzlocal 5.4.5, dateparser 1.5.1, python-dateutil
4.0.0, pytz and tzdata, and `regex` 2026.11.19 (Apache-2.0 AND CNRI-Python). CNRI-Python is the one licence
outside the GPL-compatible list: the owner accepted it as a named exception in `tools/check_licences.py`
([ADR 0007](adr/0007-outside-services-for-answers.md)). Trafilatura is imported only when a page is first
read.

The SearXNG container (`deploy/searxng/`, AGPL-3.0-or-later) is a separate program Jarvis talks to over HTTP;
its image is pinned by digest.

The development group includes ty 1.0.0 (MIT) for type checking. It has no Python dependencies.
The development group also adds coverage 7.17.5 (Apache-2.0; branch coverage in CI, `tools/check_coverage.py`), with no
dependencies of its own; Hypothesis 6.170.17 (MPL-2.0, which the FSF lists as GPL-compatible; the property tests
in `tests/`), which needs only sortedcontainers 2.4.0 (Apache-2.0, already in the lock through pip-audit); and atheris 3.1.0 (Apache-2.0, its wheel bundles
libFuzzer; the harnesses in `fuzz/`, Linux x86-64 only, so it is not installed elsewhere). Every other
installed package, development tools included, is checked by `tools/check_licences.py` in CI: its licence must be
compatible with GPL-3.0-or-later, and `uv.lock` must resolve and download only from PyPI.

The development group has aioquic 1.10.0 (BSD-3-Clause), the HTTP/3 client of the tests, and cryptography 51.0.1
(Apache-2.0 OR BSD-3-Clause), which makes their certificates. aioquic pulls in pylsqpack, PyOpenSSL and service-identity. wsproto
1.3.2 (MIT) frames the tests' WebSockets.
The HTTP/2 stack uses h2 with hpack and hyperframe.
