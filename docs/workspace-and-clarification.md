# Plan for workspace access and clarifying questions

Design and verification targets for Jarvis Web and the CLI. In one session, Jarvis spent over 20 minutes
and 79 tool calls redrawing an uploaded image because it could see the picture
but could not use the file. It then tried to create a website when the user
wanted to open the result. The goal is to use the original input, do what the
user asked and make follow-up questions easy to answer.

## 1. Give Jarvis access to the right files and settings

| Surface | Full control within the user's account |
| --- | --- |
| Web | Workspace files, artifacts and all user-facing Jarvis Web settings |
| CLI | Workspace files and artifacts only. Exclude Web settings and other Web account controls. |

Support reading, creating, editing, moving and deleting files and artifacts, and
reading, changing and resetting Web settings as applicable. Enforce these boundaries
in the tools. Keep accounts isolated. Access to a capability does not authorize
unrelated actions such as publishing a site.

Make attachments available to workspace tools as files. Preserve the original and
use it for edits. If Jarvis cannot access it, explain what is missing and ask
before substituting a redraw or searching for a replacement.

## 2. Clarify decisions that affect the result

Use the conversation and attachments first. When materially different interpretations
remain, present a selection UI in Web and the CLI. Group related questions together.
When the request is clear, proceed without a question. If such a decision comes up during
the work, the CLI finishes what does not depend on it and then asks. The menu also opens when a
short report comes before the question. The recommended choice says why in a few words.

For example, if the user wants a GIF but has supplied no subject or source, ask
“What would you like to turn into a GIF?”

```text
● An image I upload                   (Recommended)
○ A video clip
○ A new animation from a description
[ Describe what you want instead…                 ]
```

Put the recommended choice first, preselect it and align `(Recommended)` at the
right edge of its row. Show at least two more meaningful choices below it.
Always put a free-text field last. A typed answer takes precedence over the
preselection. Wait for submission before acting on the choice.

Send the answer alone. When several questions are answered, or the answer starts with `/` or
`!`, name the question on each line (`Which motion? My answer: Nod`), so a choice never runs as
a command. In Web, an answered card stays in the chat with the choice marked. It marks nothing
when the next message was about something else.

## 3. Avoid unnecessary work

Provide tested image and animation tools in the workspace, including a GIF encoder.
Use them directly and verify the result with an independent decoder. Avoid web
searches when the supplied material is sufficient. Detect repeated failures,
distinguish a permission denial from a correctable error and stop retrying when
nothing has changed. Explain the blocker briefly if the task cannot proceed.

## 4. Interpret follow-ups in context

Resolve references from recent work and recognize when the user changes subjects.
Ask when the reference is genuinely ambiguous. These examples illustrate intent
and must never become hardcoded phrase matches.

- If the user asks what Jarvis just made, briefly describe the result. For the
  animation, “It’s a looping GIF of the cat nodding.”
- If the user asks how to open it, give the shortest useful instructions. At most,
  offer a download or a direct link to the file in the workspace. Do not create
  a website or add a separate preview interface.
- If a new question names someone, avoid assuming the name refers to the subject
  of the previous task.

## 5. Keep replies concise and respect Diagnostics

Limit response-quality changes to cutting excessive explanations and unnecessary
technical detail. Leave tone and personality unchanged.

For Jarvis's own technical information, disclose only what the user can see in
the Diagnostics tab. Apply the same limit in the CLI without granting it Web
settings access. Explain failures in terms of their effect and what the user can
do next. This limit does not restrict technical answers about the user's work.

## 6. Compact long conversations and active tasks

During the animation, 46 of 71 model calls used at least 45,000 input tokens.
Jarvis shortened arguments in 23 calls and replaced 22 results with references.
It generated no summary. The last call used 50,451 tokens and the first follow-up
used 34,378. Those counts span two requests, so they cannot measure how much a
summary saved. The saved turn still contained all 79 tool calls.

### What Claude Code does

Claude Code uses the same structured summary process for automatic compaction
and manual `/compact`. A user can specify a focus. Standing instructions reload
separately, and recent versions retain paths for up to five recently modified
files so Claude can reread them as needed. See Anthropic's
[context window walkthrough](https://code.claude.com/docs/en/context-window#what-survives-compaction).

The [automatic threshold varies by model and configuration](https://code.claude.com/docs/en/model-config).
Claude Code [stops repeated compactions](https://code.claude.com/docs/en/how-claude-code-works#when-context-fills-up)
when oversized inputs immediately refill the window. Anthropic recommends
[testing which details survive](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents)
on complex tasks because a small summary can still lose critical decisions.

### Proposed behavior for Jarvis Web and CLI

1. **Budget for the next step.** Set `auto_compact_percent` in `[chat]` (1–100).
   Default to 80% of the context window
   (about 52,429 tokens for a 65,536-token window). Act earlier if the next
   call would crowd out the reply or summary. Aim for 20–30% total input
   after compaction (about 13,100–19,700 tokens), including instructions and
   tool definitions. These are Jarvis experiments. Measure the fixed cost first
   and report when required content alone exceeds the target.
2. **Separate trimming from summarizing.** Replace large, stale results with
   references early. When the threshold is reached, summarize older work even
   if trimming would make one more call fit. Use the same preservation rules
   during a task, between turns and for manual `/compact [focus]`.
3. **Keep what matters for the next action.** Preserve the current request,
   corrections and outstanding questions verbatim. Summarize decisions,
   constraints, completed actions, verified outcomes, failed approaches worth
   avoiding, open tasks and the next step. Keep recent exchanges within budget
   and retain file and attachment references. Fetch details only when needed.
   Reload trusted Jarvis instructions separately. Preserve source labels and
   permission checks so a summary cannot grant authority or repeat a side effect.
4. **Resume from the saved summary.** Save the validated summary and the last
   event it covers together. A fresh worker or reopened chat should load that
   summary and only newer events. Keep the original transcript under existing
   retention rules. Check whether Web currently restores discarded tool history
   by comparing the actual next prompt with the saved turn.
5. **Prevent loops and data loss.** Keep the previous valid state until the
   replacement passes validation. A few words never replace a long piece of work. If summarization fails or the same oversized
   result refills the window, bound retries, retrieve a smaller excerpt and
   stop with a brief explanation if safe continuation is impossible. Never shorten
   a result the model has not read unless it alone exceeds the window. Keep a stopped
   request with what it did and its source labels.
6. **Measure the result in Diagnostics.** Distinguish a trim, a successful
   summary and a failed attempt. Record the trigger, before and after counts,
   next-call input, summary cost and elapsed time. Mark estimates clearly.
   Keep summary text private.

## 7. Verify the behavior

- Test allowed file and artifact operations on both surfaces, Web settings changes,
  CLI denial of Web controls and isolation between accounts.
- Check question ordering, right-aligned labels, keyboard selection, free-text
  overrides and submission on both surfaces. Clear requests should skip the form.
- Animate a synthetic upload with distinctive markings. Verify the source remains
  intact, recognizable markings survive and decoded frames show the requested motion.
  Compare elapsed time, tool calls and failures with the original 20 minutes
  8 seconds, 79 calls and 18 failures.
- Replay paraphrased follow-ups and topic changes. Check that opening a file causes
  no writes or publishing attempts and that replies stay within the Diagnostics limit.
- Replay a long synthetic task in Web and CLI with automatic and focused manual
  compaction. Check the first call after compaction and after reopening the chat.
  Verify that old tool history stays out, the original file remains accessible,
  corrections survive and completed actions run only once.
- Compare total tokens, elapsed time and task correctness against the same replay
  without the proposed changes. Include a failed summary and an oversized result.
  Reject savings that lose required facts, weaken permissions or cause repeated work.
