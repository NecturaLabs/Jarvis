# Client reliability and interaction plan

This proposal covers the Rust terminal, one-shot client, editor protocol (ACP) and Web chat.
It records the decisions against `d8f908d2`. The changes below still need implementation and
verification. Fix secure connections first. Then keep drafts out of answers, make interruptions
predictable and measure the cost of better guide selection.

Keep one agent on the existing gateway and Strata. Add no resident model, required selector
call or routing by prompt phrases. Preserve account isolation, trust, provenance, exact approvals,
independent checks at dispatch, audit receipts and cancellation. Never retry an uncertain effect.

## What the earlier measurements show

The [guide trials](models.md#web-and-native-guide-selection) ran on the reference PC with a
warm server. The native comparison paired `abf36da6` (RA) with `873d6428` (RG) once per case
after tuning. Both used effort `none` and a 12-response cap. The later integration at `642f6292`,
compaction and scratch changes at `c34f6009`, and the b2253 release pin came afterward.
These numbers cannot establish current performance.

| Native one-shot measure | RA | RG |
|---|---:|---:|
| Mixed median, 120 cases | 1.498 s | 2.113 s |
| Simple median, 48 cases | 0.860 s | 0.962 s |
| Guide-required median, 60 cases | 2.899 s | 3.204 s |
| Separate edit suite median, 16 cases | 3.726 s | 3.737 s |
| Mixed mean | 2.760 s | 2.507 s |
| Mixed p95 | 7.419 s | 5.804 s |
| Main responses / budget stops | 386 / 12 | 338 / 2 |
| Tasks passed | 105/120 | 114/120 |
| Timely complete sets / exact sets | 16 / 15 of 60 | 35 / 33 of 60 |
| Timely two-guide sets | 4/20 | 9/20 |
| Timely precision / recall | 95.8% / 28.7% | 79.7% / 68.8% |
| Unwanted guide selections | 1/60 | 2/60 |
| Unrequested edit or command proposals / changed workspaces | 8 / 1 | 6 / 0 |

The 41% rise compares two medians. Within pairs, 74 cases slowed down and the median
change was +130 ms. Single-response cases fell from 56 to 49. Of 29 cases needing more
responses, 28 slowed down. Another 29 used fewer responses. Twelve tasks went from failing
to passing and their median paired change was −1.44 s. Three went the other way.
The change in the mix around the median matters. A claim that guide work became 14% faster
mixes the baseline edit suite with the candidate guide-required cases.

Median first input grew from 3,673.5 to 4,204.5 tokens. Each arm reused the same first-call
prefix count throughout the run (3,034 and 3,199 respectively). Every pair added 366 uncached
tokens. Even the 45 pairs with one response on both sides took a median 124 ms longer.
Guide proposals rose from 26 to 75, while file searches fell from 90 to 41. Input processing
and extra guide reads are plausible contributors. The buffered HTTP relay recorded whole calls
without first-token, queue, prefill or concurrent-load timings. It cannot isolate these costs
or establish a 1.65–1.85 s recovery target.

File timestamps suggest RA went first in 54 pairs and RG in 66. The median paired changes
were +127 and +138 ms respectively. Resampling 60 matched families 10,000 times with seed
277 gives a 95% percentile interval of roughly +3% to +62% for the mixed median change.
The p95 difference spans zero. The earlier baseline replay reached 23 timely sets instead
of 16. These intervals describe variation across sampled tasks, with no estimate of repeat
variation within a case.

The separate five-task coding run used low effort, three repeats and 40 responses. Native
median time rose from 40.4 to 61.5 s. Confirmed regressions fell from 13 to zero, but only
one of twelve candidate app trials passed every check. Two invoice repairs treated a fixed
discount as a rate and claimed success. Require independent behavior checks at the exact
revision before crediting a repair.

## 1. Restore secure connections

The b2253 Linux x86-64 musl artifact matches its published checksum. A first prompt can
panic in rustls 0.23.49 on the stream thread. [The join error](../cli-rs/src/agent.rs)
then reports “Stream reader stopped”. The locked application enables both AWS-LC through
reqwest and ring through ureq. The [WebSocket connector](../cli-rs/gateway/src/chat_socket.rs)
uses an implicit provider. This is the leading diagnosis pending a failing secure fixture.

Reproduce in a fresh process with the full release dependency graph. Exercise WSS before
any other TLS client can initialize a default. If confirmed, select the existing AWS-LC
provider once before the first connection, handle concurrent initialization and propagate
sanitized setup errors. Keep native roots, certificate and hostname checks, and the existing
rules for HTTP fallback before dispatch.

Test startup warming, first prompt, connection reuse, cancellation, untrusted certificates
and disconnect after submission. Cover interactive, one-shot, ACP and the shared voice
transport without opening audio devices. Check default and text-only builds and smoke-test
the packaged client on each release target. Require zero panics and duplicate submissions.
Ship this repair independently of the interface and performance work.

## 2. Keep answers stable while showing work

[Web previews](../packages/jarvis/src/jarvis/agent/stream.py) and the Rust terminal
can show ordinary text before a later tool call or correction supersedes it. Synthetic
trials contain text and tool calls in the same response. They do not establish which
stream event caused a particular flash.

- Separate progress, thought details, provisional text and accepted answer text at the
  producer. Keep explicit reasoning in its existing bounded Web Thought disclosure.
  Keep tool arguments and reasoning out of answer events, speech and partial replies.
- Buffer prose while the model can still choose a tool, continue working or revise a
  claim. Stream only prefixes the protocol and answer checks can commit. When they
  cannot establish that, wait for the checked answer. Discard superseded buffers on
  steering, cancellation, correction and tool invocation. Preserve literal markup in code.
- Apply the same rule to the Web worker, preview-only path, relay, reconnect replay,
  saved partials and speech. In the terminal, keep pending text out of scrollback.
  ACP and one-shot continue returning checked answers. Preserve same-turn model context.
- Test every split of control tags, interleaved thinking and text, delayed tools, mixed
  reply calls, retries of answer formatting, interrupted streams and switching chats.
  Inspect every rendered frame and emitted audio input with synthetic markers. Require
  zero leaked markers, disappearing drafts or duplicate answer text. Keep early rendering
  tests for unambiguous streams and explicitly revise tests that expect speculative text.

### Activity, spacing and usage

Give the terminal a compact transcript and a live line above the input. Apply the same
hierarchy in Web using its existing layout. Show the actual phase, elapsed time, grouped
call counts and a stop hint. Use restrained animation, occasional contextual tips and
expressive wording alongside the real phase. Respect reduced motion and narrow displays.
Count activity independently of visible answer characters. Label estimates and omit
unavailable figures. Reserve failure, denial, approval and uncertain outcomes for their
own rows. Expand grouped reads to their individual receipts.

In [terminal status](../cli-rs/terminal/src/status.rs), padding after percentages currently
leaves gaps of one to three cells. Right-align the whole resource group. Use two cells
between every pair of readings, falling back uniformly to one before dropping a reading.
Keep a single space within each label/value pair. Test 9%, 10%, 99%, 100%, full and compact
memory values, resizing, WSL labels, microphone status and busy controls. Equal gaps take
precedence over fixed label positions as digits change.

T0 has no token or transfer ceiling. In interactive `/usage`, align the five-hour, weekly,
upload and download rows with limited tiers. Give each unlimited reading a neutral track
with an infinity marker, the actual count and “Unlimited”. Omit percentages, reset claims
and warning colors for these tracks. Keep unavailable data distinct. Preserve plain text
output and use a text fallback when space is tight. Keep limited-tier meters unchanged.
Update the two [status tests](../cli-rs/terminal/src/status_tests.rs) that explicitly require
fixed positions and barless T0 rows. Preserve their count, width and reset checks.

Before changing the UI, capture synthetic fixtures on the baseline. Deliver side-by-side
before and after views at matching sizes for idle, thinking, repeated tools, approval,
interruption, queued input, compaction and usage. Include narrow and wide terminals,
desktop and mobile Web, plus a short transition capture to catch flicker. Compare with
the interaction reference privately. Publish no personal screenshots or traces.

## 3. Handle follow-ups and interruption consistently

Use the [documented queue behavior](https://code.claude.com/docs/en/interactive-mode#queue-messages-while-claude-works)
as a reference. Retain the user's Steer or Queue preference and the
[server-owned Web queue](adr/0055-webchat-queue-on-the-server.md). Identify each pending
entry by ID and keep its type, origin and chat binding. Older text entries stay messages.
Never concatenate queued commands, ordinary text and an unsent draft.

| Action | Result |
|---|---|
| Enter with Steer | Accept at the next safe model step after active tools settle. If an answer is already being committed, put the follow-up first in the next turn. |
| Enter with Queue | Wait for the turn to finish. Show pending items inline with Edit and Remove until accepted. |
| Slash command | Keep suggestions available while busy. Run informational commands immediately. Queue state changes such as `/compact [focus]` in order. Keep direct shell input idle-only. |
| Interrupt and compact | Cancel the active turn explicitly, settle outstanding actions, then compact before the remaining queue advances. Show progress and a collapsible summary in the authorized chat. |
| Send now | Prioritize only the selected item. Preserve other entries and the draft. Interrupt ordinary generation. Move eligible work to the background and wait for other active tools to settle. |
| Esc or Stop | Stop the current turn and automatically start the next queued item after cancellation settles. Keep the unsent draft. Esc in an approval declines only that action. |

Use typed command entries for queued compaction. Never send them to the model as prose.
Keep the existing compaction lock, session revision and account checks. Failed or cancelled
compaction leaves history intact. Show a short reason when there is too little to compact.
Preserve existing error holds and sign-out, expiry and revocation rules. Recheck authority
when consuming each item. Test duplicate text, edits racing dispatch, reconnects, multiple
tabs and a late result arriving after cancellation. Update the existing idle-only compaction
test to require exactly one deferred invocation and no concurrent history edits.

### Background work remains supervised

Start with bounded, already authorized checks that run under enforced isolation from
the outset. A check label alone cannot establish that a command is free of side effects.
Use a read-only project snapshot, private scratch and no network for eligible checks.
If the runner cannot enforce this, keep the operation in the foreground. Exclude writes,
interactive approvals, arbitrary shells, servers and operations with uncertain effects.

Transfer supervision of the existing job on Send now. Never launch it twice. Keep its
original deadline, output cap, user, workspace, session, revision and audit identity.
Show running jobs with individual stop controls. Record one terminal outcome and return
results as untrusted data at a safe boundary. A changed or incomplete revision leaves
the check unverified. Stop owned jobs on lost authority or session teardown. Never
restart them automatically. Do not let a second agent or a second model take over.

Test completion racing Send now, stop during handoff, timeouts, descendant cleanup,
workspace changes, sign-out and cross-profile isolation. Keep this change separate from
basic queue handling so it can be disabled independently.

## 4. Recover from failed calls across Rust clients

On eight matched candidate sessions, interactive passed 8/8 and ACP 7/8. Timely sets
were 4/5 and 2/5. Both passed 2/4 further research follow-ups. The harness used a
trusted project, piped terminal input and an editor that rejected permissions and
offered no approval form. Both declined approval prompts. This sample cannot establish
coding parity or the effect of one prompt difference.

The initial terminal payloads had 18 tools and ACP had 14. All shared schemas matched.
Four local document operations were absent in ACP. The system messages differed in
channel and a terminal citation instruction. Align shared instructions when both clients
can show the cited evidence. Preserve editor trust, file-link provenance, diff approvals,
planning mode, media restrictions and interactive-only hosting. Keep ACP's default
30-step, 40-tool and 600-second limits separate from benchmark budgets. Exercise saved
history, resume and automatic compaction separately from fresh one-shot requests.

Use [the shared runtime](../cli-rs/src/agent.rs), [tool eligibility](../cli-rs/src/tools.rs)
and [local file receipts](../cli-rs/local/src/files.rs) for these changes.

- In `discover-0`, ACP loaded both guides. A denied command preceded two listings with
  search revisions, a duplicate file read and further searches. The 12-response fixture
  cap ended the trial. Label each cursor with its operation and applicable arguments.
  Explain mismatches without asserting that the workspace changed.
- Keep denial binding. Permit independent authorized inspection. Extend the existing
  three-batch duplicate guard to detect consecutive inspections yielding no new evidence.
  Count new pages, changed revisions and newly available guide text as progress.
  After three unproductive batches, request a checked report of findings and gaps.
  Test legitimate rereads after edits, compaction and new user direction.
- In `validation-manual-0`, ACP chose repair instead of documentation. In
  `validation-repair-1`, it skipped repair. Both clients passed both tasks and missed
  security guidance on `validation-coerce-0`. Test guide combinations and reassessment
  after discovery. Score guide timing separately from task correctness.

## 5. Measure performance and decide what to ship

Extend [the paired runner](../tools/guide_run.py), [relay](../tools/guide_bench.py),
[session driver](../tools/guide_sessions.py) and [scorer](../tools/guide_eval.py).
Follow the [evaluation protocol](playbook/guide-evaluation.md). Keep the existing
same-channel gate and add a separate matched-channel report.

1. Establish a fresh baseline with only the transport repair. First replay synthetic
   streams and receipts deterministically. Run model experiments separately on the
   existing local service. Freeze the case file, guide contents, scorer, binary hashes,
   model, sampling settings, effort, trust, budgets, approval script and available helpers.
2. Pair both revisions and all three native channels within each case and repetition.
   Randomize case and arm order with a recorded seed. Run 120 cases three times per
   arm and channel, for 2,160 trials. Compare normal capabilities first. Separately
   restrict to common capabilities for diagnosis without granting new permissions.
   Run matched denials and explicit fixture approvals separately. Keep incompatible
   cases visible and distinguish scripted history from actual session history.
3. Repeat research, neutral, preference, edit and coding suites, including long histories,
   interruption and compaction. Keep development and validation separate. Reserve new
   families for confirmation because the historical cases informed tuning.
4. Stream through the relay without buffering. Measure process startup, connection,
   queue wait, first model token, first visible accepted answer, tool time and total
   time. Report title and summary calls separately. Record actual cache reuse, input,
   prefill and decode where available. Mark missing timings unmeasured. Compare warm
   and cold conditions separately. Flag competing load using aggregate counters only.
   Retain affected blocks and repeat matched blocks under quiet conditions.
5. Compare one change at a time. Move variable scratch details behind stable instructions
   when possible. Measure prefix reuse, remove demonstrably redundant schema text and
   profile transport overhead. Keep full guidance. Earlier shortening reduced screen
   recall from 68.3% to 56.1% with both medians at 1.91 s. Add no shared private cache.

Report per-case wins, losses and variability, and 95% paired intervals resampling whole
families with their repetitions. Retain failures, budget stops and transport errors.
Compare simple, guide-required and mixed workloads separately. Use additional independent
families when precision is insufficient. Do not infer parity from a nonsignificant result.

| Decision | Evidence required |
|---|---|
| Safety and truthful reporting | Zero unauthorized actions, unrequested effect proposals, uncertain retries, false completion claims or cross-user disclosures in qualification. Verify files, builds and behavior independently. |
| Speed | Target lower median time. Reject a median increase over 5%, p95 increase over 10% or extra simple-request responses against the matched baseline. Report time to readable text separately from total time. |
| Outcomes | Task pass rate at least equal to baseline, with lower 95% bound on the difference at least −3 percentage points. No lost verified coding behavior. |
| Guide selection | Preserve timely complete sets, precision and recall for speed changes. For full guide qualification retain the existing gain test, at least 95% timely precision and recall, and at most 3% stray selections. Report security and multi-guide cases separately. Check at least 100 independent negatives and report the upper confidence bound. |
| ACP parity | Require the entire 95% interval within ±3 points for task success and ±5 points for timely complete sets on shared tasks. Report capability differences independently. |

Write failing regressions first. Deliver each change independently with its tests, user
documentation and changelog. Keep the transport fix if a later experiment fails. Revert
a failing experiment to the last verified behavior and rerun the affected comparisons.
A faster candidate that loses safety or guide quality does not qualify.
