# ADR: Use only the skills of plugins from Claude Code-format marketplaces

**Status:** accepted (2026-11-26)
**Date:** 2026-11-26

## Context and problem statement

Jarvis ships a few skills and reads the owner's own ([ADR 0024](0024-owner-skills.md)). Useful third-party
skills already exist as plugins in the Claude Code marketplace format, and the owner wants to use them and
have them kept up to date, not copied into Jarvis and left to age. A plugin can also carry code (hooks,
commands, agents, MCP servers, scripts), and Jarvis runs no plugin code, no MCP server and one agent only. How
does Jarvis take third-party skills and keep them current?

## Considered options

1. Copy chosen skills into the repository at a pinned release (vendoring). Rejected by the owner: it ages, and
   it needs its own update machinery.
2. Read the owner's coding-agent plugin folders. Rejected: Jarvis never uses the owner's agent setup, and those
   plugins carry code for other agents.
3. Jarvis keeps its own copies of marketplaces it is told about, in the Claude Code format, and uses only their
   skills.

## Decision outcome

Chosen option 3.

- **Format.** A marketplace is a Git repository with `.claude-plugin/marketplace.json` (a `name` and a list of
  plugins). A plugin's source is a folder of that repository (`./` or `./path`), a GitHub repository or an
  https Git address; a source that pins a `ref` or `sha` is refused, since Jarvis follows the latest. A plugin's
  `skills/<name>/SKILL.md` files, with their front matter `description`, are its skills, named `plugin:skill`.
  A skill name that plugins of two enabled marketplaces share is read from neither (`jarvis doctor` says so),
  because `always_on` and `hide` name a skill without its marketplace and one would take the other's approval.
- **Skills only.** Hooks, commands, agents, MCP servers, scripts and settings are never read or run
  (`jarvis plugins` names those a plugin holds). Jarvis starts nothing from a downloaded repository: Git is the
  only program involved, with hooks off, https only, no links written, no submodules and none of the owner's own
  Git configuration, started through the CLI's launcher.
- **Config.** `[plugins]` lists `marketplaces` (edited only in `config.toml`, defaulting to NecturaLabs's own),
  the `enabled` plugins, the skills `always_on` in each channel (`chat`, `voice`, and since 2026-11-29
  `coding`, which every channel uses instead of its own in coding mode, so a reply style for talk stays out of
  programming work), and `auto_update`. **Nothing is fetched while
  `enabled` is empty**, so a default install contacts nobody; no third-party plugin is enabled by default.
- **Storage.** Jarvis's own folder, `<data_dir>/plugins/`, closed to the file operations like its config and
  state, and read once per process like the owner's skills: only folders and regular files that are the owner's
  alone (not writable by group or others), opened without following a link, within size limits (16,000 bytes a skill file; at most 8,000 bytes for an always-on body and
  12,000 for a channel's). A skill over the limit is not always-on and `jarvis doctor` says why.
- **Use.** An always-on skill's body (front matter removed) is appended to that channel's prompt under a header
  Jarvis writes and followed by a closing line Jarvis writes: the closing line marks where Jarvis's own words
  resume, but the text between is still third-party text the model reads. It changes how the model works and grants nothing. **An always-on skill is in the system
  prompt, a trusted context, by the owner's choice of enabling it always-on**; the owner accepts that its text
  steers the model like their own instructions, bounded by the policy in code. Any other skill is listed as
  third-party with a short description and read with `read_skill`, which gives it as outside text
  (`Origin.PLUGIN_SKILL`, not trusted) under the same heading and closing line, with its angle brackets
  spelled out like any outside text (a long skill is read in parts, each between the two lines, so the
  closing line is kept), so an action that changes something after it needs a yes, as after a web page.
  Descriptions are cut at a sentence or word end, never in a word; `[plugins] hide` leaves named skills out of
  the list and out of `read_skill`; a `requires:` front-matter line of tool names leaves a skill out of a
  channel without them; and Jarvis adds its own note to the report-style skills it knows (after the guidance line when
  always on, after the wrapper when read with `read_skill`, where the skill's text could imitate it): top five findings first, only what was read, never quote a
  secret, ask which folder. The system prompt tells the model once, for every
  kind of skill, that a skill's how-to is to be followed for the owner's task while it grants nothing and never
  overrides Jarvis's rules or the owner's words. A plugin's text never widens an operation: policy,
  confirmation and audit are in code.
- **Updates, not pinned.** Each repository is shallow-cloned once and then, to update, cloned again beside
  the old copy and swapped in whole (the old one stays as `.old` until the next update), after checking that
  the new commit builds on the old one (a rewritten history, or more than 100 commits ahead, is a failure the
  owner resolves). A repository over 50 MB is refused and removed; clones ask the host to skip files over 1 MB.
  A clone is stopped while it runs once it passes the cap. An update first asks the remote for its HEAD and
  downloads only when it moved. A swap interrupted between its two renames is undone at the next load or update
  (the `.old` copy is renamed back). Folders under `<data_dir>/plugins/` are named by host, path and a digest
  of the address, and a link anywhere in that path stops a download.
  `jarvis update --apply`, and its daily timer, do this before Jarvis's own update when `auto_update` is on;
  `jarvis plugins update` always does. Each change is audited with the commit before and after, and
  `jarvis doctor` shows each marketplace's commit and date and any failed update.

### Consequences

- Good: third-party skills are used and tracked without copying them, and a plugin's code never runs.
- Bad: following the latest commit means upstream changes reach the model's instructions without review. The
  owner chose this over pinning. The limits are that it only guides the model, every operation still passes
  the policy in code, the audit shows each change, and only plugins the owner enabled are fetched. A hostile
  update to an enabled plugin could still steer the model within what the policy allows, as the owner's own
  words could.
- Bad: a plugin host that points a source at a name resolving to a private address is not stopped by Jarvis
  (Git does the lookup); a source must be a public host name, never an IP address or a name without a dot.
- Neutral: Git must be installed, and an update needs the network; with the network down a failed update is
  reported and the last downloaded text stays in use.

## Amendment (2026-12-01): a new commit waits before it is used

The owner approved this change after the practices audit (finding S-08). It amends **Updates, not
pinned** and the second **Consequences** bullet: an upstream change no longer reaches the model's
instructions at the next update without a delay or a look.

- **Still the latest, after a wait.** Jarvis still follows each repository's newest commit, but moves to
  one only after it has waited `plugins.cooldown_days` (default 7, 0 to 90; 0 is the earlier behaviour).
  The wait counts from when Jarvis **first saw** the commit as the remote's newest, never from the commit's
  date, which its author sets and can backdate. The sightings are kept in `<data_dir>/plugins/.seen.json`
  (the owner's alone, written whole under the update lock, at most 20 commits a repository): a file that is
  unreadable, not the owner's alone or not in the expected shape counts as empty, which only starts the
  waiting again.
- **Which commit.** An update moves to the newest commit seen that has waited long enough, which may be older
  than the remote's newest: a head seen later never restarts an earlier one's wait. With none, the
  repository is **held**: nothing is downloaded, the installed text stays in use, the update is audited as
  `held` with the commit and when one will be allowed, and `jarvis doctor` says so. A first download is held
  too, except a first install: a marketplace downloaded in the same run, or `jarvis plugins install` together
  with its marketplace (see "A new plugin repository waits too" below).
- **Review.** `jarvis plugins review [NAME]` clones the waiting commit beside the installed copy, shows the
  changes to the skill files only (`skills/<name>/SKILL.md`, the files the loader reads) with the names of
  the other files that changed, and removes the clone. It also shows the marketplace file's changes and the
  plugin repositories the new file names that the installed one did not. What it shows is cleaned of control
  and invisible characters, is shown as text whatever the repository's own file attributes say (`git diff
  --text`), and is never run or given to the model. `jarvis plugins review NAME --accept COMMIT` records
  that commit as accepted, so the next `jarvis plugins update` or `jarvis update --apply` takes it at once;
  it is audited as `accepted`. It names one repository and at least the first 32 characters of the commit id
  the owner read about (12 would let a prepared twin commit match), so it covers that commit only, and it is refused when the changes were too long to be
  shown in full (the wait still applies).
- **On the branch.** The commit moved to must be the newest commit of the clone or an ancestor of it. The
  clone holds the newest 100 commits; a ready commit further back is looked for by deepening the history,
  300 commits at a time up to 1000, and the same is done to show that the installed commit is still behind
  the new one (the earlier limit of 100 commits ahead is now 1000). A commit that is in no history of the
  repository (it was force-pushed away) or is no ancestor of the newest commit is forgotten and audited as
  `dropped`; every ready commit is tried against the one clone, newest first, and the first on the branch is
  used. A commit further back than 1000 commits, or a `merge-base` that fails for any other reason, is not
  dropped and does not block an older ready commit; if none is used the repository's update fails, so a busy
  repository is never silently skipped. A commit that
  was seen and then replaced is never installed. Git answers these questions from the clone alone and never
  fetches the object asked about.
- **Audit.** Every `updated` event names the files that changed between the two commits (up to 100 names and
  the total), separately which of them are skill files, and the plugin repositories its marketplace newly
  names. A held commit is audited when its newest commit or the time it may be used changes, not at every
  check.
- **What stays the same.** Only enabled plugins are fetched, every operation still passes the policy in code,
  and the size limits are as before.
- **A new plugin repository waits too.** The first download of a plugin repository that Jarvis has never
  downloaded (its folder is not there) waits for the same wait, from when Jarvis first saw its newest commit,
  whenever its marketplace was installed before this run: an update that points a plugin at another
  repository, a new plugin, or one the owner enables later. Nothing is recorded for this: it is worked out
  from the folders present, so a crash, a failed save or a marketplace that renames itself and back cannot
  lose the hold. `jarvis plugins review PLUGIN@MARKETPLACE` shows the repository's skill text as a change
  from nothing, and `--accept` with the commit id takes it at the next update. The update audits the
  repositories a marketplace newly names (`new_sources`). Only a first install is not held: a repository
  whose marketplace is downloaded in the same run, or which `jarvis plugins install` finds with its
  marketplace. `jarvis plugins install` of a plugin whose repository would wait enables the plugin and says
  that the repository waits and that `jarvis plugins review` takes it, instead of downloading it. A
  repository whose first download failed in the run that installed its marketplace is held the next time.
- **A revert is not a removal.** A malicious commit that upstream reverts with a new commit, rather than a
  force-push, is still taken once its own wait ends, and the revert after it; a revert that should keep a
  commit out has to be a force-push (which is never installed), or the owner has to review the repository.

## Amendment (2026-12-23): the files are written without the repository's attributes, and in Rust

- **What is reviewed is what is read.** A repository is cloned without its files. They are written once a commit is
  chosen, and Git takes their attributes from the empty tree, so each file is byte for byte the one in the
  repository, whatever its `.gitattributes` say.
- **What a review shows.** Every letter that is invisible or that ends a line, but for the line end itself, is shown
  as `?`, so new text always stands on a line of its own that begins with `+`. A change is only whole, and can only be
  accepted, when all that Git said of it was read.
- **Names, depth and number.** A file name that is no text is shown with a replacement character. A repository that
  nests more than 100 folders, or that holds more than 100,000 files and folders, is refused. The files are counted
  before Git writes any. Neither keeps the other repositories from their update.
- **What Git gets.** It has no home folder, so it finds no saved login (`~/.netrc`), and it looks for no repository
  above the plugins' folder. So a repository that asks for a login cannot be used. What a review fetches counts for
  the 50 MB, too. Git may take 2 GB of memory, and it ends with Jarvis, however that ends.
- **Rust.** `jarvisctl plugins` and the doctor's notes are Rust (`host-rs/services/src/plugins/`), with the rules
  above and the folders, lock and record of the Python version, which still updates plugins in
  `jarvisctl update --apply`. What both say and allow is in `contracts/plugins.json`.
- **Uninstalling** takes the same lock, disables the plugin before it deletes anything, and keeps a repository that
  another enabled plugin uses.
