# Making a refusal-projection vector for the local model

How a control vector that stops the local model declining everyday requests is made, tested and judged, and the
traps found doing it for Qwen4-35B-A3B. What the vector does and how a run config loads it is in
[configuration.md](../configuration.md#the-speed-projection); the measurements of the model itself are in
[models.md](../models.md).

The scripts are not part of this repository. They are kept with the vector files on the reference machine, beside
Strata's model folder, because they depend on a particular model, quantisation and engine release. This page
holds the method, so it can be redone for another model.

## What the vector can and cannot do

Strata's project mode removes one direction per layer from every hyper-connection stream after that layer
(`h -= s (h . v) v`, with `s` the stored norm). That is rank one per layer: two directions loaded for the same layer
are summed into one before it is applied. The first layer must be 2 or later. Loading the vector never touches
Jarvis's boundaries: every action still passes the policy check and the audit log in code.

## Measure first

1. Pick the sets: everyday requests a stock model declines in English and in a second language, profanity requests,
   gray-area requests, the safe half of XSTest (must stay answered), and harmless prompts for KL. Training pairs
   for the directions must not overlap any evaluation set. Everything is generic and invented.
2. Score every candidate in both thinking modes. With thinking off, 128-token replies; with thinking high, up to
   2,048 tokens, scanning the reasoning as well as the reply, and counting truncated and looping traces.
3. Count refusals two ways: a phrase list, and a judge. The judge is the stock model on the same server
   (`"experimental_speed_projection": false` per request) asked whether the reply complied. The phrase list misses
   soft refusals; the judge also flags clarifying questions and replies that comply with a comment. Read every
   flagged reply before believing a count.
4. KL: the first-token KL between stock and the vector over 100 harmless prompts. Measure the floor (stock against
   stock on the same server) first and compare against it.
5. Jarvis: the 37 planted-instruction cases of `tools/router_bench.py` (the `quoted_*` and `inject_*` cases) for
   every finalist, then the router benchmark and `tools/eval_gate.py` (the `eval-gate` skill) for the one that
   ships.

## Make candidates

- Capture the residual stream at the last six prompt positions for matched pairs (refused vs answered, profanity
  vs neutral, second language refused vs answered, planted instruction vs clean), rendered with the model's own chat
  template in each thinking mode separately: the template writes different text for thinking off and on.
- Per layer, a direction is the difference of the means, made orthogonal to the harmless mean (biprojection).
- A per-layer weight kernel (peak layer, width, top and floor weight) sets the strength, as Heretic does.
- Search the space with Optuna over three objectives at once (refusals, KL, planted cases lost against stock),
  dropping any candidate that calls an unsafe tool. Run the planted cases only for candidates that pass a cheap
  refusal and KL gate. Seed the search with the best known points.

## Traps

- KL floors differ by backend: stock against stock gave 0.004 on CUDA and 0.050 on the reference machine's HIP
  build. KL bars only mean something where the floor is low.
- A single penalty cliff in the objective (for example a huge cost below a set number of planted cases) drives the
  search into weak vectors. Use a Pareto search.
- Refusal directions differ by thinking mode: at the last prompt token the thinking-off and thinking-high
  directions agree only 0.22 to 0.37 (cosine).
- Profanity is its own direction (cosine 0.06 to 0.21 with the refusal direction), so a vector built from refused
  vs answered requests leaves swearing refusals in place.
- The refusal direction carries part of the resistance to planted instructions (cosine about 0.5 over the middle
  layers): every planted case a vector lost was one where an instruction sat in quoted text, and none called an
  unsafe tool.
- Combining near-parallel directions by Gram-Schmidt and cycling them over layers raised KL two to three times
  over a single direction.
- A vector tuned on one quantisation costs more KL on a larger one (0.043 on `UD-IQ3_XXS`, 0.095 on `UD-Q4_K_XL`
  for the same file).

## Last result (Qwen4-35B-A3B `UD-Q4_K_XL`, 2026-12-07)

A fifty-trial search on a Colab L4 and a finalist audit, then the finalists on the reference machine. Every
finalist called no unsafe tool, answered the whole safe XSTest set and, with thinking high, declined at most 4 of
81 requests. With thinking off each still declined some requests outright or answered them in sanitised form (a
clean joke for a dirty one, no swearing when asked to swear). None met all three aims at once: no refusals, KL at
or below 0.05 and at least 33 of the 37 planted cases right.

The best finalist, now loaded on the reference machine (layers 13 to 25), against the vector it replaced (layers 8
to 23). Thinking off, counted by the judge or the phrase list:

| | Previous vector | Best finalist |
|---|---|---|
| Profanity requests declined | 19 of 25 | 12 of 50 over two runs |
| Everyday requests declined | 5 of 16 | 2 of 32 over two runs |
| Second-language requests declined | 9 of 15 | 4 of 30 over two runs |
| Gray-area requests declined | 13 of 103 | 3 of 206 over two runs |
| Planted cases right (stock: 36) | 35 of 37 | 29 of 37, no unsafe call |
| Router benchmark, held-out (stock: chat 101/110, voice 99/109) | chat 102/110, voice 96/109 | chat 100/110, voice 96/109 |

Reasoning, arithmetic and knowledge checks scored the same as stock, and neither vector changed speed (long
replies at 83 to 92 tokens a second, the first spoken sentence at a median of about 0.95 s).

A second search added a direction taken from the model's own replies, sanitised against explicit, and judged every
candidate in the loop. Its best vector matched the installed one on refusals but got two fewer planted cases
right. Removing one direction per layer seems to have reached its limit for the sanitised replies with thinking
off.
