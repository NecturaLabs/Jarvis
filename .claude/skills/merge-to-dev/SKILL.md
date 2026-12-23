---
name: merge-to-dev
description: How a finished Jarvis topic branch reaches `dev` and the live checkout without waiting for CI - review and local checks first, merge `dev` in, push to `dev`, update the live checkout, then look at the CI run, and what to do when it is red or `dev` moves meanwhile. Use when a reviewed change is ready to land, and before pushing anything to `dev`.
---

# Merge a topic branch into dev

`dev` takes direct pushes: no pull request and no wait for CI (`AGENTS.md`, Git). The review and the local checks
come before the push, CI after it. Releases are cut from `dev`. Leave `main` alone: only there GitHub requires a
pull request and green checks.

1. **Ready.** A behavioural change has had the `jarvis-reviewer` agent and every blocking finding is answered;
   changed docs and PR text had `jarvis-slop-check`. Docs and `CHANGELOG.md` changed in the same commits as the
   behaviour. The affected tests and `uv run .lint/check.sh` pass: the commit hook runs both where it is installed.
2. **Merge `dev` in.** `git fetch origin`, then in the topic's worktree
   `git merge --no-edit origin/dev` (skip when `origin/dev` is already an ancestor). Resolve conflicts by keeping
   both sides' intent; in `CHANGELOG.md` and docs keep every entry. Rerun the affected tests of the resolved
   files. The merge commit carries the `Assisted-by:` trailer like any other.
3. **Land:** `git push origin HEAD:dev`. If it is refused because `dev` moved, go back to step 2. Never force it.
4. **Live:** the main checkout stays on `dev` and the owner's Jarvis runs from it, so bring it up to date with
   `git -C <main checkout> merge --ff-only origin/dev` and restart the services only if they were running
   (`systemctl --user try-restart --job-mode=ignore-requirements jarvis jarvis-speech`: without the option systemd also starts a
   model server that is off).
5. **CI:** `gh run list --commit <sha>` once the runs are done. If one is red, read `gh run view <id> --log-failed`
   and fix the cause on `dev` before other work (a regression test first for a bug), or revert the merge when the fix
   takes long. Never re-run until green, skip a test or weaken one.
6. **After:** remove a topic's worktree and branch only when you created them, or the owner asked, and only once
   they hold nothing that is not on `dev`.

Never force-push, rewrite pushed history or skip hooks (`--no-verify`).
