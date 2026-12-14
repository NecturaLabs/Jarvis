# Testers playbook

Operating Jarvis's tester gateway, limits, workspace sharing and tester releases
([ADR 0061](../adr/0061-testers-run-jarvis-on-their-own-computer.md), [testers.md](../testers.md)).

## Verify terminal redraws

Run `uv run pytest -q tests/test_tui_resize.py tests/test_tui_monitor.py tests/test_tui_interactions.py` with audio
disabled. Check both the terminal writes and the live screen. A screen snapshot alone
can miss a second banner pushed into scrollback. In a private tmux session with
isolated state, resize a tall terminal down by five rows and back, then type `/` at
80 columns by 12 rows. Check the suggestions, draft and permission row together.
Repeat in Kitty with native scrollback. A multiplexer can hide resize behavior.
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
Check a search, a page read, an artifact preview and the result in `/steps`.

## Onboard a tester

1. Start the HTTPS backend as in [web-chat.md](../web-chat.md). Use `--owner` only when approving
   your own account with `--allow` or `--allow-google`.
2. Run `uv run python -m jarvis.webchat --state-dir <dir> --allow <id>` for a Discord account.
   For a Google account replace `--allow <id>` with `--allow-google <email>`.
3. Have them open the web chat once, sign in and accept the current terms of use.
4. Set a tier if different from T1 (default):
   `uv run python -m jarvis.webchat --state-dir <dir> --tier T2 <account>` or use **Whitelist & users > Accounts**.
5. Point them to **CLI & ACP** in the desktop sidebar. For a separate tagged
   build, share its release installer.

## Verify the service installer

Build the site with its public `--page` and backend `--api` origins. The site builder uses
`tools/build_user_wheel.py` to package the client and fills in `scripts/install-client.sh`
and `scripts/install-client.ps1`. Both download the same wheel and verify its SHA-256
before installing it. Run `tools/check_user_package.py --wheel <path>` on the wheel
under `cli/`. Check a fresh sign-in and an update with an existing account. A different
gateway must leave that sign-in alone.

## Monitor usage and cache hits

- Print every account's tier and token use, followed by Strata's cache hit rate
  `uv run python -m jarvis.webchat --state-dir <dir> --usage`.
- In the web chat, open **Whitelist & users > Accounts** to inspect bars, change tiers, reset token
  or transfer windows, pause/unpause an account, or revoke signed-in computers.
- When several testers run concurrently, raise `strata.conversation_cache_slots` so each active
  conversation keeps its prompt cache.

## Revoke or pause access

- One computer: tester runs `jarvis logout`, or revoke it from **Connections > Devices** or **Accounts**.
- Temporary pause: pause the account in **Accounts** (blocks both web chat and CLI immediately).
- Revoke access with `--revoke <id>` for Discord or `--revoke-google <email>` for Google.
- Terms update: bumping `TERMS_VERSION` pauses every computer until its owner accepts the new terms.

## Artifacts and isolated sharing

- Artifacts live under `artifacts/{research,plans,code,html,notes}/` in each account's workspace and
  are managed in the web chat's **Artifacts** tab or via `artifact_create` / `artifact_update` /
  `artifact_list` / `artifact_delete`.
- Per-artifact sharing (`private`, `public` link `/a/<id>`, or per-artifact `whitelist` of Google
  emails or Discord IDs) uses `artifacts.sqlite3` and an isolated `jarvis-viewer` cookie kept strictly
  separate from `access.sqlite3` and Jarvis web chat approval.
- Shared HTML artifacts render only inside a sandboxed `<iframe sandbox="" srcdoc="...">`.

## Check the tester package

Run the three **Tester CLI** jobs before publishing. Each installs the wheel into a fresh Python 3.14
environment and checks it with `tools/check_user_package.py`. Running the checks in the owner environment
alone can hide missing distribution metadata or dependencies. The wheel tests need both `pytest` and
`pytest-timeout` at the versions pinned in `pyproject.toml`.

## Cut a tester release

1. Set the repository variable `TESTER_SERVER_URL` to your web chat's canonical `https://` origin
   (Settings > Secrets and variables > Actions > Variables) if you want `jarvis login` to work
   without `--server`.
2. Push a version tag `v*` (or trigger `.github/workflows/release.yml` via `workflow_dispatch`).
3. The workflow builds `jarvis_tester-<version>-py3-none-any.whl`, runs
   `tools/check_user_package.py` to confirm zero owner modules or heavy dependencies leaked, and
   attaches the wheel, `.sha256`, `install-tester.sh` and `install-tester.ps1` to the release.
