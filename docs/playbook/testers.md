# Testers playbook

Operating Jarvis's tester gateway, limits, workspace sharing and tester releases
([ADR 0061](../adr/0061-testers-run-jarvis-on-their-own-computer.md), [testers.md](../testers.md)).

## Onboard a tester

1. Start the HTTPS backend as in [web-chat.md](../web-chat.md). Use `--owner` only when approving
   your own account with `--allow` or `--allow-google`.
2. Run `uv run python -m jarvis.webchat --state-dir <dir> --allow <id>` for a Discord account.
   For a Google account replace `--allow <id>` with `--allow-google <email>`.
3. Have them open the web chat once, sign in and accept the current terms of use.
4. Set a tier if different from T1 (default):
   `uv run python -m jarvis.webchat --state-dir <dir> --tier T2 <account>` or use **Whitelist & users > Accounts**.
5. Share the one-line installer (`install-tester.sh` on Linux/macOS, `install-tester.ps1` on Windows).
   If `TESTER_SERVER_URL` was not set for the release, give them the backend HTTPS URL for
   `jarvis login --server <url>`.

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
