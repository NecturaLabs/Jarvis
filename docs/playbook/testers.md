# Testers playbook

Operating Jarvis's tester gateway, limits, workspace sharing and tester releases
([ADR 0061](../adr/0061-testers-run-jarvis-on-their-own-computer.md), [testers.md](../testers.md)).

## Verify terminal redraws

For every terminal layout change, test a running client at several sizes. Start
wide and tall, shrink to a short window, try a narrow one, then grow it again.
Include 28×5, 40×18, 80×12 and a wide desktop above 160 columns. Resize while
typing, inside Config, while Usage loads, during a streamed answer and after it
finishes. Check the draft, active selection, shortcuts, session title and footer.
Close each panel and check the banner divider still spans the window once, with
no extra lines. Below six rows the prompt borders give way to the controls.

Run `cargo test --locked -p jarvis-terminal` in `cli-rs/` with audio disabled. Check both the terminal writes and the live screen. A screen snapshot alone
can miss a second banner pushed into scrollback. In a private tmux session with
isolated state, resize a tall terminal down by five rows and back, then type `/` at
80 columns by 12 rows. Check the suggestions, draft and permission row together.
Repeat in Kitty with native scrollback. With Num Lock on, press Esc during a reply while
a large paste is still in the draft. Check that the marker survives, no key
report appears, and sending expands the paste once. Drag backwards across a
wrapped draft, wait for the copy count to fade and replace the selected text.
A multiplexer can hide resize behavior.
Compare the full history before and after resizing with a draft, a completion and a panel
open in turn. Each completed answer must appear once. Check that a draft stays editable
at the bottom and blank rows do not accumulate between submitted turns. Kitty clears
a marked prompt on resize but retains space down to its hardware cursor.
Use a fake gateway and stub `gh` for offline checks. Check the network stub is loaded
inside the client interpreter before issuing requests. Run the gateway fixture and
terminal in a disposable profile with network access disabled. Delay Usage by two
seconds and move between tabs before it returns. No arrow sequences should appear.
Send a shell request followed by typeahead in one write. Approval must still be
pending. Choose Allow once, confirm, cancel a long command and verify the next prompt.
Check a search, a page read, an artifact preview and each result with Ctrl+O.
Scroll across two long answers and resize while the question is pinned. Check that
each question appears once in native scrollback on exit. Resume the session and compare
the time and token rate on each reply with the original. Delay title generation, rename
the session and start another. Check both names in `/resume` after the delay.

## Onboard a tester

1. Start the HTTPS backend as in [web-chat.md](../web-chat.md). Use `--owner` only when approving
   your own account with `--allow` or `--allow-google`.
2. Run `uv run python -m jarvis.webchat --state-dir <dir> --allow <id>` for a Discord account.
   For a Google account replace `--allow <id>` with `--allow-google <email>`.
3. Have them open the web chat once, sign in and accept the current terms of use.
4. Set a tier if different from T1 (default):
   `uv run python -m jarvis.webchat --state-dir <dir> --tier T2 <account>` or use **Usage**.
5. Point them to **CLI & ACP** in the desktop sidebar. For a separate tagged
   build, share its release installer.

## Verify the service installer

Build the site with its public `--page` and backend `--api` origins. From **CLI & ACP**,
run the command for each platform in a fresh profile. Run `jarvis`, approve the matching
device code, then reopen it and check that it skips sign-in. Check `jarvis acp` from an
editor. A second installation must preserve the selected gateway and sign-in.

## Monitor usage and cache hits

- Print every account's tier and token use, followed by Strata's cache hit rate
  `uv run python -m jarvis.webchat --state-dir <dir> --usage`.
- In the web chat, open **Usage** to inspect bars, change tiers, reset token
  or transfer windows, or pause and resume an account.
- When several testers run concurrently, raise `strata.conversation_cache_slots` so each active
  conversation keeps its prompt cache.

## Revoke or pause access

- One computer: the tester runs `jarvis logout`, or signs it out in **Settings → Account**.
- Temporary pause: pause the account in **Usage** (blocks both web chat and CLI immediately).
- Revoke access with `--revoke <id>` for Discord or `--revoke-google <email>` for Google.
- Terms update: bumping `TERMS_VERSION` pauses every computer until its owner accepts the new terms.

## Artifacts and isolated sharing

- Artifacts live under `artifacts/{research,plans,code,html,notes}/` in each account's workspace and
  are managed in **Files → Artifacts** or via `artifact_create` / `artifact_update` /
  `artifact_list` / `artifact_delete`. The pages of reports and plans come from `jarvis-tools`; without it Jarvis
  can save only Markdown and code.
- Per-artifact sharing (`private`, `public` link `/a/<id>`, or per-artifact `whitelist` of Google
  emails or Discord IDs) uses `artifacts.sqlite3` and an isolated `jarvis-viewer` cookie kept strictly
  separate from `access.sqlite3` and Jarvis web chat approval.
- HTML artifacts render only as documents of their own in a sandboxed frame, where no script runs but the one of
  Jarvis's reports, by its hash in `contracts/pages.json`.

## Check the native client

The **Native client** workflow runs the [verification script](../../cli-rs/verify.sh) on x64 runners for
Linux and Windows and on a Mac with Apple silicon, and checks the Windows installer. It runs for each pull request and each push to `dev`
that changes the client. Each target has five jobs: `lint`, `client` (the client's unit tests), `program` (the
tests that start it), `crates` (those of the other crates) and `release`. Open the one that failed. `bash cli-rs/verify.sh <target> <part>` runs one part, and all of them without a part.
The `release` job signs its manifests with a temporary key. GitHub keeps the test archives and manifests for seven days.
Keep the archives out of the public installer.

## Verify the editor client

Run `cargo test --locked --test runtime` in `cli-rs`. Its ACP tests start `jarvis acp`
over real pipes with an isolated home and an offline gateway.
For a manual check, start `jarvis acp` in a disposable profile. Keep stdin open
until the prompt response arrives. EOF cancels work, including pending approvals.
Compare effort names at the client boundary before the gateway maps them to
the served template. To check the mapping, run
`uv run pytest -q tests/test_webchat_gateway.py::test_gateway_routes_cli_effort_like_host_chat`.

## Publish a CLI build

The **Web client binaries** workflow builds the native client for x64 Linux, x64 Windows and Apple silicon, on each push to a
topic branch that changes the client and when you start it by hand. Set the GitHub Actions variable
`JARVIS_WEB_RELEASE_ORIGIN` to the public HTTPS origin that hosts the installers. Each build embeds this origin
and the number of commits reachable from the source commit, including merges.
Use a full checkout. Publish only when that commit is the tip of `dev` and
`git rev-list --count HEAD` exceeds the live build in `/cli/release.json`.
Rebuilding the same commit keeps its number. Never replace a published build
with different bytes under the same number. The site builder reads the number
from every executable.

Linux and Windows on ARM64 and Macs with an Intel processor have no new builds for now, and an installed client keeps
the build it has. The live release still offers its files for Linux and Windows on ARM64. The site takes files of one
build only, so the next release must drop those two. To do that:

- Take them out of `TARGETS` in `tools/webchat_site.py` and out of `sha256.json`.
- Let `install.sh.in` and `install.ps1.in` say that there is no build for that system.
- Correct what names the systems: `README.md`, `docs/testers.md`, the page's `InstallClient.tsx` and
  `tests/test_webchat_service.py`.

Download all three `web-*` artifacts from the same checked commit with
`gh run download <run> --pattern 'web-*' --dir <folder>`. Put the executables
in one directory. Record their SHA-256 digests by target in
the installer templates’ `sha256.json` file and the corresponding source commit in the installer
templates. Keep the Windows `.exe` suffix on disk only.

Build with `python3 tools/webchat_site.py --page <site> --api <gateway> --client-dir <binaries> --out <site-folder>`.
Publish that folder, verify the live manifest and installers, then commit the
pins and source links. That follow-up commit does not renumber the release.
Each later automated web build downloads the pinned files from the live site and verifies them again.
If a file is missing or changed, the build fails. Restore it from the matching
workflow artifacts with `--client-dir`. Never use the disposable distribution test archives.

## Check a CLI repair

1. Run `uv run python tools/prompt_size.py --client --json` in the checkout.
   It estimates the prompt and each tool group's schemas from `contracts/catalog.json`.
   Keep model, effort, permission mode and context fixed between runs you compare.
2. Exercise a new project, a blind review and a guided repair in separate disposable
   folders, then run the same sequence in one conversation. Include a non-UI repair,
   an interrupted append and a read-only request. Keep expected outputs outside the
   project. Record first attempts, interventions, tool denials, regressions, time
   and token use for at least three runs per condition.
3. For a rendered check, capture the build exit and digest. Use fresh handles to
   inspect real inputs, keyboard focus, both scroll axes and reload. Change a single
   expected behavior and confirm the corresponding assertion fails. Check the
   original controls, content and artwork again after the repair.
4. Use `uv run python tools/audit_stats.py PATH/TO/FIXTURE.jsonl --outcomes --json` on a fixture log for
   terminal attempt counts. The default text report uses these counts when available.
   Use `--json` alone for historical call health. The historical call metric excludes ordinary non-OK
   results. Never infer the reason for a refusal from a count.

### Check cancellation

Run the cancellation tests of the client and the gateway.

```sh
(cd cli-rs && cargo test --locked --workspace cancel)
uv run pytest -q -m "not local" tests/test_webchat_gateway.py tests/test_webchat_listen.py -k cancel
```

### Compare CLI builds

1. Pin the installed build, engine, weights, context, effort, deadlines and
   tool limits. Check the delivered task text against the enforced time limit.
   Stop before inference if they disagree. Disable unavailable operations in
   the isolated client configuration.
2. In a disposable workspace, collect a blank submission and a reference change
   with the same collector as the CLI. Compare the changed files in the workspace,
   archive and fresh verifier. Cover additions, removals and missing outputs.
   Keep reference code and tests out of the agent environment.
3. Save the original CLI JSON, process exit, request timestamps and grader
   result separately. Count started tools from receipts. Keep refused edits,
   skipped checks, timeouts, failed patches and grader errors separate.
4. Wait for the last model request to finish or confirm cancellation before
   starting another case. Exclude setup errors, overlapping calls, conflicting
   budgets and invalid grades from comparisons. Keep the raw records intact.
   Compare only matching cases with complete evidence.

### CLI routing sample

A local Ask run used the same model, high reasoning effort, 65,536-token context,
ten initial tools and synthetic preferences. Each variant ran a review, a repair,
a UI audit and a code-only request three times. With only the prompt changed, the
server counted a mean of 1,921 input tokens. With only the schemas changed it
counted 2,278. With both changes it counted 2,156. All 27 project requests
started by listing files. None of the nine code-only requests called a tool.

In a separate design exercise, all nine requests loaded the matching web, React
or Apple section. These numbers measure routing only. A selected guide says
nothing about the quality of the resulting design or whether the task finished.
