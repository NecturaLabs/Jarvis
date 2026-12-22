# ADR: Serious actions, bypass as "skip permissions", and commands for coding work

**Status:** accepted (2026-11-29); amended 2026-11-30: the serious check fails closed, outside text
makes a coding command serious, and git's own configuration is read-only in the sandbox; amended 2026-12-01
(below): what a transcript search finds counts as outside and private; amended 2026-12-02 (below): only text
from off the PC makes a coding command serious; amended 2026-12-02 (below): Jarvis's own command is serious; amended by [ADR 0041](0041-nothing-asks-before-an-action.md) (2026-12-02): nothing asks before an action; amended 2026-12-03 (below): a serious call made over other audio, with PC audio not listened to, is refused;
amended by [ADR 0056](0056-no-refusal-without-an-echo-check.md) (2026-12-10): no refusal for other audio without an echo check
**Date:** 2026-11-29
**Amends:** [ADR 0002](0002-typed-operation-policy.md), [ADR 0016](0016-headless-browser.md),
[ADR 0031](0031-pc-audio-authority.md)

## Context and problem statement

With `boundaries.bypass_consent` on (the owner's choice), Jarvis still stopped to ask about some
actions: every browser click or typing (`browser_act` asked even with bypass on, ADR 0016), and
every `pc_shell` command (the confirm key, never skipped). Building a game in the chat, the owner
was asked "may I press …?" over and over. The owner wants bypass to work like a coding agent's
"skip permissions": everything runs, and only a dangerous command waits for the owner. Some
actions are serious enough to need the owner's yes even then, a restart or a shutdown among them,
and Jarvis should be able to do those too. The coding work needs a terminal of its own: `git`,
`bun`, tests and builds in a project folder.

## Decision outcome

**A serious tier.** An operation can say which of its calls are serious (`Operation.serious`,
which returns why in a few words, or nothing). A serious call:

- is asked about whatever the consent mode, a `safe` one included;
- is refused, before any question, for a request heard in PC audio, with or without audio
  authority (ADR 0031);
- is never lowered by an operation's own reason to run unasked (`Operation.unasked`);
- is a no when nobody answers. In the chat a yes-or-no question now closes after
  `chat.ask_timeout_s` (5 minutes by default, the same timer as `ask_owner`), so the model goes
  on without the action. A declined serious call tells the model to take the safest course: not
  to try it again another way, but to go on without it or say what is left;
- keeps its class otherwise: a serious `strong` call still needs the confirm key, so it is refused
  where there is none (the chat, `jarvis ask`).

A serious check that fails counts as serious.

**What bypass skips.** With consent bypassed, a `confirm` verdict runs unasked as before, and so
does a `strong` one for an operation that can tell its serious calls apart: `pc_shell`. A `strong`
operation with no serious check (`stop_process`) keeps the confirm key. `deny` still refuses.
`browser_act` no longer always asks: it follows bypass like any `confirm` action. With consent on
"ask", nothing changes.

**Serious shell commands** (`jarvis.pc.serious`, used by `pc_shell` and `run_command`), read from
the command's words: raised rights (`sudo`, `su`, `doas`, `pkexec`, `run0`); power changes
(`shutdown`, `reboot`, `poweroff`, `systemctl reboot`…); ending a login session; disk writes and
mounts (`dd`, `mkfs`, `fdisk`, `mount`…); ending other programs (`kill`, `pkill`, `killall`);
deleting folders (`rm -r`, `find -delete`); recursive permission changes; `git push`, and git
commands that throw away work (`clean`, `reset --hard`, `checkout .`); `gh`; publishing a package;
and a download run as a script. Every simple command counts: each part of a pipeline or list,
what runs in `$( )`, backticks and `<( )`, inside `if`, `for` and `{ }` blocks, after a wrapper
(`env`, `nohup`, `timeout`, `xargs`…) and its options, through `sh -c` (`-lc` too), `eval` and
`find -exec`, and a git verb after git's own options. A command that cannot be parsed is serious.
This is a safety net, not the boundary: a harmful command it does not know still runs unasked.

*Amended 2026-11-30 (the logic audit found the check read commands differently from bash, so
`echo a#b; sudo reboot`, a second `find -exec`, `c=rm; $c -rf ~` and `watch 'sudo reboot'` ran
unasked):* the command is read as bash reads it (quotes, escapes, a backslash-newline, `#` only
at the start of a word, a keyword only where a command starts), and it fails closed. Serious
besides the list above: a command it cannot read for certain (a quote or `$( )` left open, a
here-document, a process substitution, a command word the shell expands or globs, an expanded
word among the arguments of a program whose arguments decide, such as `systemctl $verb` or
`git $verb`); a wrapper's command string (`watch '…'`, `flock -c`, `env -S`, `ssh host '…'`),
read again; every `find -exec`; a shell or interpreter reading code from input or handed it as
text (`| bash -x`, `python -c`, `perl -e`, `node -e`, awk calling `system`); `xargs` running a
shell or such a program; git's own files (a path through `.git`) and configuration writes
(`git config`, `init --template`, `clone -c`); and the names it lacked (`systemctl hybrid-sleep`,
`isolate`, `kill`, `fuser -k`, `hyprctl dispatch killactive`, Omarchy's system and package
commands, `git branch -d -f`, `npm unpublish`, `uv publish`, `twine upload`, `docker push`,
`rm *`). An expanded argument of a program whose arguments do not decide (`echo $f`, `git commit
-m "$(cat msg)"`) stays readable, so everyday loops and messages are not asked about.

**`run_command`, for coding work.** In coding mode, in the chat (ADR 0023's T3 Code threads
included), the model gets `run_command`: one shell command in a project folder the file
operations may write. It is `confirm`, so with bypass it runs unasked unless serious. The boundary
is a sandbox, not the command's words: `bwrap` inside the same limited user scope as `pc_shell`
(`systemd-run --user --scope` with memory, CPU, task and run-time limits, behind `setpriv
--no-new-privs`), with `/usr` and `/etc` read-only, the configured tool folders (bun, node)
read-only and on `PATH`, an empty home and `/tmp` of its own, the project folder as the only
place it can write, no other part of the owner's home, the network on (`bun add`, `git clone`)
but fenced by Landlock to TCP connects on ports 53, 80 and 443, with abstract sockets and signals
kept inside (the shared network namespace would otherwise let a command reach T3 Code, a browser's
debugging port or other services on loopback, and the user manager ignores IP filters on a user
scope),
a clean environment with `CI=1` so tools run headless, and commits made in Jarvis's name. When it
ends, everything it started is killed. It is refused for a request that is not the owner's own
(PC audio, a scheduled job) and offered only where `bwrap` is installed.

*Amended 2026-11-30:* a command in a request that outside text came into (a page, a file, an
issue) is serious, so under bypass it is asked, not run: the text may have asked for it. It is
asked rather than refused, since coding work reads issues and docs all the time. And in the
sandbox the project's `.git` folder is a mount point of its own with its `config`,
`config.worktree`, `hooks` and `info` read-only (the same in submodules' and worktrees' git
folders; a missing `hooks` or `info` is an empty read-only one), so a command can commit and
fetch but cannot plant `core.fsmonitor`, an alias, `core.hooksPath` or a hook that would run
outside the sandbox at the owner's next `git status`. `pc_shell` now refuses a scheduled request
too, as `run_command` does.

**`schedule_add`** (amended 2026-12-01, the logic audit, MA-3). A scheduled request (`do`) added by a
request that holds outside text (a page, a file, a listing) or was heard in PC audio is serious:
words that were not the owner's could otherwise set a request that acts again and again on its own,
unasked under the bypass. It is asked about once, as it is added; heard in PC audio it is refused, as
any serious call is. A reminder only says words and stays unasked. Outside text the conversation
only remembers from an earlier request counts too, so the owner's own request is asked about once
then; and a check made outside any request counts as serious, since nothing says whose words they are.

**`pc_power`.** Suspend, restart, shut down or log out, and cancel. Every change is serious; a
request heard in PC audio or a scheduled one is refused. After the yes, a user timer
(`systemd-run --user --on-active=10`) runs `systemctl suspend`, `reboot` or `poweroff`, or
`uwsm stop`, ten seconds later, so Jarvis can answer first and the owner can still say cancel.
logind decides whether the session may. Amended 2026-11-30 (the logic audit, PCF-4, PCF-10): a
cancel runs without a question whatever the consent setting (`Operation.unasked`), as a question
could outlast the ten seconds and a cancel only makes things safer; the operation's lowest class is
`safe` for that, and every change stays asked because it is serious. The timer is made with
`--collect`, so a change the system refused leaves no failed unit to block the next one, and a
cancel stops the timer and the service one at a time and clears a failed service.

**Audio authority from the command line.** `jarvis pc-audio --authority on|off` sets the same
saved grant the spoken `pc_audio_authority` sets (ADR 0031), lasting until changed. It is
audited as `pc_audio_authority` with `via: cli`.

**`open_app` presets.** `[apps] programs` ships with Omarchy's terminal (`xdg-terminal-exec`),
default browser (`omarchy-launch-browser`) and file manager (Nautilus) beside Spotify.

## Consequences

- With bypass on, an approved `pc_shell` setting means a misheard everyday command runs with no
  read-out. `pc_shell` stays off by default, still refuses PC audio and outside text in its own
  check, and every serious command still waits for the key.
- The serious list is words, so a harmful command it does not know runs unasked under bypass.
  For `run_command` the sandbox bounds the harm to the project folder and the network; for
  `pc_shell` it is the owner's choice to turn the shell on.
- `run_command` can write files that run later outside the sandbox: `package.json` scripts,
  `.envrc`, and the git configuration of a repository the command made itself (the read-only
  binds cover repositories that existed when it started). They run the next time the owner uses
  bun, direnv or git in that folder. A command that writes `.git` paths or git configuration by
  its words is serious, and one after outside text is asked.
- The fence is by port, not by address: the home network and the tailnet are reachable on ports
  53, 80 and 443, which the web tools refuse. A stricter fence (a network namespace that drops
  private ranges) would cost a dependency and break local package mirrors and LAN services a
  project may use on purpose.
- The fence covers TCP connects and abstract sockets, not UDP.
- `pc_power` acts after Jarvis has answered, so a change the system then refuses (an inhibitor
  holding off a suspend) is not reported.
- `browser_act` under bypass clicks and types on public pages unasked. The browser is still fenced
  by the proxy (ADR 0016), and typing into a password field is still refused.

## Alternatives

- A per-operation `always_ask` flag (ADR 0016's) asked about every click and gave no way to tell a
  harmless command from a harmful one.
- Lowering every `strong` operation under bypass would let `stop_process` end programs unasked;
  it has no way to say which ends are serious, so it keeps the key.
- Running `run_command` without a sandbox, guarded by the serious list alone, would leave the
  owner's home writable by any command the list misses.
- A network namespace of its own (`pasta`, `slirp4netns`) would fence loopback by address, but
  needs a package this PC does not have; the port fence keeps a project's tests from reaching a
  server of their own on another port, which `browser_preview` covers for pages.

## Amendment (2026-12-01): asking is the default, and a floor under bypass

A new install asks before acting: `boundaries.bypass_consent` defaults to `false` from config schema 2,
and a first `jarvis setup` on a terminal asks the owner which mode they want. The 1-to-2 migration writes
`true` into a file that relied on the old default, so a running install keeps the owner's choice.

Under bypass, `boundaries.bypass_floor = "trifecta"` (the default) still asks before a call that sends
words off the PC (`Operation.sends_words`) while the conversation holds both outside text (web, a message,
a picture, remembered outside text, and what PC audio carried or a request heard there, which is a
stranger's speech) and private data (a file, a command's output, PC audio). Those three together are what
lets an instruction in outside text carry the owner's data away; each alone stays unasked as before.
`"none"` restores the behaviour above. The kept question is audited as `consent = "kept by the floor"`.

Limits: a file or a command's output counts as the owner's data only, though it can hold text the owner
fetched (a downloaded page, `curl` output); counting it as outside text too would ask before every search
after a file read, which is the asking mode the owner turned off. The floor covers the operations that
send words off the PC (`outbound`), not a shell command that reaches the network (`pc_shell`), which the
serious list and the owner's choice to turn the shell on bound instead. Under bypass a paste is the
owner's own words, so it is not outside text either. ADRs 0015 and 0018 say bypass is the default; from
schema 2 it is the default only of a config written before.

## Amendment (2026-12-01): what a transcript search finds

Text a search of the session transcripts gives back (`Origin.TRANSCRIPT`, ADR 0036) can be a page's or a
caller's words kept in an earlier session, so the floor counts it as both outside text and the owner's private
data: with it in the conversation, a call that sends words off the PC is asked about under bypass.

## Amendment (2026-12-02): only text from off the PC makes a coding command serious

The owner chose, on 2026-12-02, that a coding command is asked about only for outside text from off the PC.
Before, any outside text made every later `run_command` serious, including the project's own files and the
output of the command before (`bun test`). A coding session reads both all the time, so every command was
asked about even with consent bypassed. Now a command is serious when the request, or the conversation it
remembers, holds a web or Reddit page, a message, a paste, a picture, a song's details, PC audio, an earlier
session read back, or a summary of any outside text. The PC's own text does not count: the owner's files,
command output, a process listing, a skill (`policy.ON_THE_PC`). A remembered conversation holding only such
text marks the request `memory-own`, which every other guard treats as it treated `memory` before. A turn
that read the PC's own text and then text from off it is remembered by the second. The risk accepted is that
of a file or a program's output written to steer the model (a cloned repository's README, a dependency's
install output), which may now get a command run unasked; the serious list still asks for the commands that
do the most harm.

## Amendment (2026-12-02): commands kept running in the background

The owner asked, on 2026-12-02, for Jarvis to run a project's own dev server for the whole of the work and link
it, and to stop exactly what it started when done. `run_command` takes `background`: the command runs in the same
sandbox and limits, for up to `background_max_s`, with a free port in `$PORT`. It is recorded by its systemd scope
and process id and ended only by that scope (`stop_command`, a cleared conversation, leaving coding mode, or the
chat window closing, as its sandbox dies with its parent). Binding was never fenced; a watcher now ends a
background command whose scope listens on any address but 127.0.0.1 or ::1, so a server is not reachable from the
network. A background command is weighed like any other: `confirm`, and serious by the same rules.

## Amendment (2026-12-02): Jarvis's own command is serious

A review of long-term memory ([ADR 0040](0040-long-term-memory.md)) found that a shell command could run
`jarvis memory forget 3 --yes`, or `jarvis ask --yes ...`, and so read or change what Jarvis keeps with no request
behind it: for a caller heard in PC audio under the owner's grant, and unasked while consent is bypassed. The
command line has no provenance, so the tools' own rule (only the owner's own request) cannot hold there.

`serious_command` now finds every run of Jarvis's own command serious unless it only reports: `jarvis` alone,
`--version`, `--help`, `status`, `doctor` and `help`. That covers `memory`, `forget`, `ask`, `acp` and the
settings (`consent`, `tools`, `pc-audio`), by its name wherever its file is, after a wrapper, in a command
string and after `uv run` or `python` (there a word may be an argument, so a path counts only in a `bin`
folder; the amendment of 2026-12-03 below widens this); an argument the shell would expand makes it unreadable, so serious. A serious command is
refused for a request heard in PC audio and asked about whatever the consent setting. It stays a safety net:
a script that imports Jarvis, or a copy of the command under another name, is not read.

## Amendment (2026-12-02): the command a Python runner starts is judged

`uv run` runs any command in the project's environment, the system's own included, so `uv run rm -rf build`
deleted a folder as plain `rm -rf build` does, but was not serious: uv was not read as a wrapper. `uvx`,
`uv tool run` and `pipx run` do the same when handed a package to lend its environment (`uvx --from pip
uname -s` runs the PC's own `uname`). Now the words after `uvx`, and after the first `run` of `uv` or `pipx`
whatever stands before it (so an option's value, `uv --directory build run`, cannot hide it), are read for
the command they start. A word right after an option written without `=` may be its value or already the
command, so it is judged as a command and the reading goes on; the first word that can only be the command is
judged with its arguments, and those are the command's own. So `uv run pytest tests/*.py`, `uv run pytest
$FILES` and `uv run pytest -k mount` stay what `pytest` with those arguments is, while
`uv run --python-preference only-system rm -rf ~` is serious. The runners' options known to take no value
(`_RUNNER_FLAGS`) are passed over without that doubt. An option's value may itself be spelled `run`
(`uv --directory run run rm -rf ~`), so a later `run` is read too while it stands before the command the
reading from the earlier one found. A word the shell changes (`$v`, `r?n`) before the first `run` of `uv` or
`pipx`, or anywhere in a `uv` or `pipx` command without one, could be `run`, so the command is not read for
certain and is serious: `uv pip install $PKG`, `uv add $pkg` and `pipx install *.whl` are asked about,
the price of not telling such a word from a hidden `run`.

## Amendment (2026-12-03): a Jarvis file outside a `bin` folder is read when one of its commands follows

After a wrapper, or after `uv run` or `python`, a word may be an argument, so the first amendment read a path
of Jarvis's name only in a `bin` folder: `env tools/jarvis forget --everything` was not serious, to keep
`timeout 60 ruff check src/jarvis tests` and `ls src/jarvis` (a folder of that name) from being so. Now such a
path also counts when what follows it is one of Jarvis's own commands (`JARVIS_COMMANDS`, held equal to the
command line's list by a test), past its own `--agent` flag (and an abbreviation of it) and a `--`. Jarvis's
command line takes no other option before its command and refuses an unknown command, so a path followed by
a dash word (`pytest src/jarvis -k memory`), by another program's words (`ruff check src/jarvis tests`) or by
nothing is no run. The price: a folder of that name followed by a word that is also one of Jarvis's commands
(`timeout 5 rsync -a src/jarvis setup`) is serious, and so is a lint or test run over a `jarvis` folder
followed by a folder named like one of Jarvis's commands (`timeout 60 ruff check src/jarvis tools`). That
costs little since ADR 0041: a serious command is refused only for a request heard in PC audio, one PC audio
played over and a scheduled one; the owner's own request runs it. A new command of Jarvis's must be added to
`JARVIS_COMMANDS`; the test fails until it is.

## Amendment (2026-12-03): a brace expansion is unreadable, and more package runners start a command

Two kinds of command got past `serious_command` (#110, found by the security review of the #108 fixes).

**Brace expansion.** Bash expands `{a,b}` and `{1..3}` before it runs the command, so `su{do,} reboot` runs
`sudo` while the word as written is `su{do,}`. A word that has an unquoted `{`, a later unquoted `}`, and a `,` or
`..` anywhere between its first `{` and its last `}` (outside every kind of quote, as bash reads them:
`s{"ud",}o` expands, `'{a,b}'` does not) is now marked expanded, as a `$` is: unreadable, so serious, as the command word and among the
arguments of a program whose arguments decide (`rm -r{f,} ~`, `env tools/jarvi{s,x} forget`,
`uv ru{n,} sudo reboot`). The outermost pair decides, not any balanced one, because bash
reads `{a},}` as one expansion (`rm {a},}-rf ~` runs `rm a}-rf -rf ~`); a fuzz of every word of up to seven of
`{ } , . a` against bash 5.3 found no expansion the rule misses. `{}` (find's), `{a}`, `${VAR}` (already an
expansion), a lone `{`, a `{` never closed and a `,` or `..` outside the braces (`@{u}..HEAD`) expand nothing
and are no mark: `find . -exec ls {} +` and `git log --format='{%H}'` stay not serious.
The price: `rm file{1,2}.txt` and `systemctl status a{,b}` are read as unreadable, like `rm $f`.

**Other package runners.** Each of these starts any command in an environment of its own, the system's
`sudo` and `rm` included, as `uv run` does (amendment of 2026-12-02), and is read the same way: `poetry run`,
`pdm run`, `hatch run` (also its `env:command` form and `+filter` words), `conda run`, `mamba run`,
`micromamba run`, `pipenv run`, `rye run`, `volta run`, `fnm exec`, `asdf exec`, `pnpm exec` and `dlx`,
`npm exec` and `x`, `yarn exec` and `dlx`, `bun x` and `bun run` (which runs any program on `PATH`), `mise
exec` and `x` (the command after the first `--`, or in `-c` wherever it stands; with neither, every word
that is no option and no `tool@version` is judged as where the command could start), `corepack` (a wrapper: the
tool it names is read as that tool) and, with the command as their first word, `npx` and `bunx`; also
`python -m` of the Python ones (`python3 -m uv run sudo reboot`, also `python3.14t`, the free-threaded
build, and `python3.14d`, the debug build). The command after the subcommand and the tool's options is judged
like any other, and an unknown option of theirs is handled as `uv run`'s are (`_RUNNER_FLAGS`): the word after
it may be its value or already the command, so it is judged as a command and the reading goes on, which fails
closed exactly where the next word could be the command. An option's value that is a whole command line
(`npx -c 'sudo reboot'`, `pnpm exec -c …`) is read as one. For `uv` and `pipx` a word the shell changes
anywhere before a `run` is unreadable; for the rest only a changed word up to their subcommand is, so
`npm install ./pkg/*.tgz`, `poetry add $pkg` and `pnpm install $PKG` stay what they are. Everyday forms stay
not serious: `npm test`, `npm run build`, `poetry install`, `pnpm build`, `pdm sync`, `poetry run pytest`,
`npx prettier --check .`. These tools still reach the checks of their own names when they start nothing, so
`npm publish --tag exec` is a publish. The price of failing closed after an option of an unknown kind: the
next word may be its value or the subcommand, so an unquoted glob or `$VAR` there could be a hidden `exec`
and reads as serious (`pnpm --filter ./pkg/* test`, `npm --prefix $DIR test`, `npm -C $DIR run build`), and a
value judged as a command word may be a program's name by chance (`conda run -p /opt/env pytest tests/*.py`:
`/opt/env` is `env`, whose arguments include a glob). Not read: a script a project defines (`npm run
build`, `yarn run`, `poetry run my-script`) runs what the project's files say, as `make` does; `bundle exec`,
`nix-shell --run`, `direnv exec`, `asdf env` and the like are not read yet.

## Amendment (2026-12-02): with consent bypassed, nothing is asked

The owner, after a session in which questions kept getting in the way of plain requests: never ask. With
`boundaries.bypass_consent` on, a serious call runs unasked like any other, a `strong` one needs no confirm
key (a grant of PC audio's authority included), and `boundaries.bypass_floor` is no longer read. `deny`
still refuses, a serious call heard in PC audio is still refused (and `pc_power` refuses a scheduled
request too), and a caller without the grant still cannot act (ADR 0031). With bypass off, everything above stands. Bad: a serious command the
model was talked into by a web page or a file runs without the owner seeing it; the owner chose that.

## Amendment (2026-12-02): nothing asks before an action

A serious call is never asked about now (ADR 0041). It is refused where no owner can be sure of it: heard in PC audio, made while PC audio had just played, or made by a scheduled job; otherwise it runs. `boundaries.bypass_consent` is gone.

## Amendment (2026-12-03): a serious call over other audio, with no echo check

**Withdrawn 2026-12-10 by [ADR 0056](0056-no-refusal-without-an-echo-check.md); kept as history.**

The places a serious call is refused (heard in PC audio, just after PC audio, scheduled) gain one: a
microphone request made while another program plays audio, or that cannot be told, when PC audio is not
listened to, so no echo check ran (#114; [ADR 0041](0041-nothing-asks-before-an-action.md), amendment of
the same date). It is refused with the reason `serious, other audio unchecked`, as a statement, never a question.

## Amendment (2026-12-22): what a command leaves for git is looked at

The read-only mounts keep a command from changing the settings and hooks that a project has. They cannot stop it from
making new ones that git gets to from the project. Tried with git 2.56, each of these ran a program of the command's
choice at the owner's next `git status`: a new `.git/commondir`; the `.git` file of a submodule pointed elsewhere,
replaced by a folder or by a link; and a repository that the command made and added to the index.

- Before and after a command, git itself says what it would start: `git status` and `git diff` run in a sandbox
  (`pc/gitlook.py`) without a network, where every write is thrown away and only git's own programs and `grep` can be
  started: no file of the project and no shell, which would read one. The sandbox shows the repository the project is in,
  the owner's own git settings and the libraries of these programs. Git's own trace (`GIT_TRACE2_EVENT`) names each
  program and the repository that starts it. What git would start only since the command is planted, unless the owner's
  settings for every repository name it. `pc/gitguard.py` then puts back what was there or renames what led there, asks
  git again, and says so in the command's result and the audit log.
- What would start a program later counts too: a filter or a pager in a repository's settings, a `post-index-change`
  hook, and a repository that takes its files or settings from outside the project.
- When git cannot be asked (it is missing, fails, or takes over 20 seconds), nothing is refused or changed. The result
  and the logs say that it was not checked. A command can bring that about, and what it planted then stays.
- Both looks together took 21 ms in a small repository, 35 ms with a submodule and 40 to 47 ms in Jarvis's own, on a busy
  PC.
  About 30,000 files, or eleven submodules, take some 140 ms.
- The owner's settings for every repository may lie in the project, as in a repository of dotfiles. What was in them is
  the owner's in each new repository too. A new program in them, or a link in their place, is put back as well.
- Rejected: following git's rules in Jarvis's own code, with a list of harmless settings. Two reviews found over a
  dozen ways around it, and it took ordinary clones and the owner's own changes for planted ones. Rejected: a systemd
  scope for each look, as for the command, since it adds 30 ms; that no program but git can start there is stricter.
  Rejected: an empty file mounted over a missing `commondir`, since git then finds no repository at all. Rejected: every
  new repository refused, since `git clone` and `git submodule add` are ordinary work.
- **Left open.** A repository in the project that no index names, and what git's other commands start (commit hooks,
  aliases, an editor): both count once someone uses git in a repository that a command made. A program among the
  project's files that the owner's settings name, whose text a command can change. A background command can change git's
  folders while it runs; they are looked at when it ends and before the next command. Nothing looks when Jarvis itself
  is killed first. What is changed as a session closes is only in the logs and the audit log. A change of the owner's own that has git start a new program, made while a command runs, cannot be
  told from the command's: it is put back, and the result says so. A background command can run for hours, so this can
  undo a `git-crypt unlock`. Git must not store such files as they are then: a filter whose programs were taken away gets
  `required = true`, which stops `git add` and `git commit` with "clean filter failed" (tried with git 2.56). The result
  names the filter. `git status` and `git diff` stop too, at a file that changed under it, until the owner unlocks again.
