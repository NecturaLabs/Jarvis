---
name: release
description: How a Jarvis release is prepared and published - the version bump, the dated changelog section and the release notes from tools/release.py, then the signed tag and GitHub release on dev. Use only when the owner asks for a release or for the first one; a release is never started on an agent's own judgment, and the tag is made only when the owner asks for it.
---

# Release Jarvis

Releases follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html) and the changelog follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Releases are tagged and published from `dev`, and only
when the owner asks. `main` is not used (`AGENTS.md`, Git).

1. **Ready.** `dev` is clean and its tip passed CI (`gh run list -b dev`). Its Rust programs are published:
   `gh release view "$(uv run python tools/pack_host_programs.py tag)"` finds them (ADR 0077), so a release needs no
   build of its own. Read the `## [Unreleased]` section of
   `CHANGELOG.md` against `git log <last tag>..dev`: every user-visible change has an entry under the right
   heading, and none is missing or false. Run `jarvis-slop-check` on the entries.
2. **Choose the version.** Below 1.0.0 a breaking change raises the minor number and anything else the patch
   number; from 1.0.0 a breaking change raises the major. The very first release is `0.1.0`, the version
   `pyproject.toml` already holds. Say the choice and why in your report.
3. **Prepare it** in a topic worktree (`chore/release-X.Y.Z`), never on `dev` directly:

   ```sh
   uv run python tools/release.py X.Y.Z --dry-run     # read the notes first
   uv run python tools/release.py X.Y.Z > <scratch>/notes-X.Y.Z.md
   ```

   It sets the version in `pyproject.toml` and `uv.lock`, cuts Unreleased into `## [X.Y.Z] - DATE` with one
   heading per type, rewrites the link references, prints the notes on stdout and the tag commands on stderr. It
   refuses a version that is not above the current one (except the first release), an empty Unreleased section
   and a missing lock entry. For the first release also change the sentence at the top of `CHANGELOG.md` that says
   there are no tagged releases.
4. **Check.** `uv lock --check`, `uv run jarvisctl --version` (it must print `X.Y.Z`), `uv run python tools/check_docs.py`,
   the affected tests (`tests/test_release.py` at least) and `uv run .lint/check.sh`. Commit
   `chore(release): X.Y.Z` with exactly the three files it changed, then land the topic as `merge-to-dev` says.
5. **Publish, only when the owner asks.** Tag the preparation commit once it is on `dev`, then publish
   the notes:

   ```sh
   git tag -s vX.Y.Z -m "Jarvis X.Y.Z" <the commit on dev>
   git push origin vX.Y.Z
   gh release create vX.Y.Z --title "Jarvis X.Y.Z" --notes-file <scratch>/notes-X.Y.Z.md
   ```

   Never move or delete a pushed tag; a mistake is fixed by the next patch release.
6. **After.** Fast-forward the main checkout to `dev`; `jarvisctl update` there prints
   `version <old> → X.Y.Z`. Set the Releases row in `docs/playbook/practices-audit.md` to the date.

Done when: the changelog has the dated section and an empty Unreleased; `git tag -v vX.Y.Z` verifies the
signature; the GitHub release exists with these notes; `jarvisctl --version` on the tagged commit prints `X.Y.Z`.
Without the owner's ask for step 5, done is the merged preparation commit and a report that says the tag is
waiting for the owner.
