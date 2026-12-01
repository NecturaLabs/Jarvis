---
name: merge-to-dev
description: The CI-first way a finished Jarvis topic branch reaches `dev` - review first, merge `dev` into the topic, push the topic, wait for its CI run on that exact commit, then push the same commit to `dev`, and what to do when CI fails or `dev` moves meanwhile. Use when a reviewed change is ready to land, and before pushing anything to `dev` or `main`.
---

# Merge a topic branch into dev

`dev` and `main` take only a commit that already passed CI (rulesets "CI for dev" and "CI for main"), so the merge
commit is made on the topic branch and tested there first (`AGENTS.md`, Git). `main` is the release branch: merge
to it only when the owner asks.

1. **Ready.** A behavioural change has had the `jarvis-reviewer` agent and every blocking finding is answered;
   changed docs and PR text had `jarvis-slop-check`. Docs and `CHANGELOG.md` changed in the same commits as the
   behaviour. The affected tests and `uv run .lint/check.sh` pass.
2. **Merge `dev` in.** `git fetch origin`, then in the topic's worktree
   `git merge --no-edit origin/dev` (skip when `origin/dev` is already an ancestor). Resolve conflicts by keeping
   both sides' intent; in `CHANGELOG.md` and docs keep every entry. Rerun the affected tests of the resolved
   files. The merge commit carries the `Assisted-by:` trailer like any other.
3. **Push the topic** (`git push origin HEAD:<topic>`) and find the CI run for that exact commit:
   `gh run list -b <topic> -w CI --json databaseId,headSha`. Wait with `gh run watch <id> --exit-status`.
4. **CI failed:** read `gh run view <id> --log-failed`, fix the cause on the topic (a regression test first for
   a bug), push, and wait again. Never re-run until green, skip a test or weaken one.
5. **Land:** `git fetch origin`; if `origin/dev` is still an ancestor of the tested commit, push that same
   commit: `git push origin HEAD:dev`. If `dev` moved meanwhile, go back to step 2: the new merge needs its own
   CI run.
6. **After:** the main checkout stays on `dev` and the owner's Jarvis runs from it, so bring it up to date with
   `git -C <main checkout> merge --ff-only origin/dev` and restart the service only if it was running
   (`systemctl --user try-restart jarvis`). Remove a topic's worktree and branch only when you created them, or
   the owner asked, and only once they hold nothing that is not on `dev`.

Never force-push, rewrite pushed history or skip hooks (`--no-verify`), and never push a commit to `dev` that its
CI run did not test.
