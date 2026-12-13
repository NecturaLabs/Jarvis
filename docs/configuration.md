# Configuration

Every setting lives in one TOML file, validated when Jarvis reads it. This page is written from
`src/jarvis/config.py`; the code wins if they differ.

## Where things live

| What | Where (default) | Set by |
|---|---|---|
| Config file | `~/.config/jarvis/config.toml` (`$XDG_CONFIG_HOME/jarvis/`); the folder is mode 0700 and Jarvis's files in it 0600 | `jarvis setup`, `jarvis pc-audio`, or by hand |
| The profile in use: `live` or `sandbox` | `~/.local/state/jarvis/profile`, one word; default `live` | `jarvis profile`, or ask Jarvis |
| The sandbox's own config and state | `~/.config/jarvis/sandbox/` and `~/.local/state/jarvis/sandbox/`, both mode 0700 ([ADR 0043](adr/0043-sandbox-environment.md)) | made when the sandbox is first chosen |
| Strata profile (generated) | `~/.config/jarvis/strata-profile.json` | `jarvis setup` |
| Jarvis's own Voxtype settings (generated) | `~/.config/jarvis/voxtype.toml`, `voxtype-card.toml` for Whisper on the graphics card, and `voxtype-speech-test.toml` for `jarvis speech-test` | `jarvis run`, at each start; `jarvis speech-test` |
| Your own skills | `~/.config/jarvis/skills/<name>.md`, the folder and files yours alone ([ADR 0024](adr/0024-owner-skills.md)) | you, by hand; read at the next `jarvis restart` or chat window |
| User units | `~/.config/systemd/user/jarvis.service` and `jarvis-strata.service`; `jarvis-update.timer` and `jarvis-update.service` while automatic updates are on | `jarvis setup`, `jarvis update` |
| Install record | `~/.local/state/jarvis/installed.json` (mode 0600): the units Jarvis wrote, the environment and `jarvis` link the installer made, model folders Jarvis made | `jarvis setup`, the installer, `jarvis update --auto`; `jarvis uninstall` removes what it lists |
| The `jarvis` command | `~/.local/bin/jarvis`, a link to the checkout's `.venv/bin/jarvis`, made only where no file of that name is | the installer |
| Strata API key, Spotify tokens, audit log, action count, reminders and scheduled requests, Strata log | `~/.local/state/jarvis/` (`$XDG_STATE_HOME/jarvis/`): `strata.env`, `spotify-token.json`, `audit.jsonl` (and five older `audit.jsonl.1` to `.5`), `actions.json`, `schedule.json` (and its `schedule.json.lock`), `strata.log` | Jarvis; the key, token, log, count and jobs files are mode 0600 |
| Jarvis's workspace: what it makes without a path, exported chats | `~/Documents/Jarvis` (`files.workspace`), mode 0700; its `workspace-files.json` list of files Jarvis made is in the state folder | Jarvis makes it (when it starts, at `jarvis setup`); you may use it too |
| Wake, VAD and voice model files | `data_dir`; the installer sets it to `$XDG_STATE_HOME/jarvis/models` on a fresh install | `uv run tools/get_models.py` or [manual model setup](models.md) |

[`config.example.toml`](../config.example.toml) in the repository lists every key at its default, with no
personal values: copy it to `~/.config/jarvis/config.toml` and change what you need. A missing config file
means all defaults. An unknown key, an out-of-range value, a malformed file or a
`schema_version` newer than this release reads is an error that names the file and key; `jarvis` exits
with status 2.

A file from an older release still loads: Jarvis brings it up to the current `schema_version` as it reads
it (`config_migrate.py`, one step per version; a file without `schema_version`, which only a hand-written one
lacks, counts as the current version), and
`jarvis doctor` says what that changes. `jarvis update` writes the result as its last step, once the
restarted services answer, so a rollback never meets a file the older version cannot read; the next
settings save writes it too. Either keeps the old file once beside it as `config.toml.v<N>.bak` (mode
0600). A chat window still running the older version refuses the new file until it is reopened. A key a release took out without a step is ignored with a
warning in the log until the next version drops it.

| From | To | What the step does |
|---|---|---|
| 1 | 2 | Asking before acting became the default (until schema 3). A file without `boundaries.bypass_consent` gets `bypass_consent = true` written, the default it was made with, so an update changes nothing on a running install. |
| 2 | 3 | Nothing asks before an action ([ADR 0041](adr/0041-nothing-asks-before-an-action.md)). `boundaries.bypass_consent`, `boundaries.bypass_floor`, `audio.confirm_window_s`, `audio.confirm_key_s`, `audio.pc_audio_grant_s` and `audio.confirm_blocks_on_pc_speech` are taken out, and a class set to `confirm` or `strong` is taken out of `boundaries.classes`, so that tool runs as it ships; `deny` stays. Each removal is noted. |
| 3 | 4 | Spoken acknowledgements (#119): `audio.acknowledge` replaces `audio.heard_cue`, which is taken out. `heard_cue = false` becomes `acknowledge = "off"` unless the file sets `acknowledge`; `true` leaves the new default, `"spoken"`. The change is noted. |
Paths and names may not contain control characters, because they are written into systemd units.

The config file names your apps, folders and accounts, so Jarvis keeps it private: every save, `jarvis setup`
and each start of the voice service make `~/.config/jarvis` 0700 and the files Jarvis keeps in it
(`config.toml`, `strata-profile.json`, `voxtype.toml`) 0600, and `strata.log` 0600, whatever an older version
left. `jarvis doctor` fails with the `chmod` command to run when other users can still read any of them. Your
own skills in `skills/` are yours: Jarvis never changes their modes.

The service log (`jarvis logs`, the journal) is at INFO: what Jarvis heard, each wake word's score, what it
decided and why, and any warnings. Beside it Jarvis writes the same records as JSON lines to log files with
request labels, and keeps them for three days (`[logging]` below; `jarvis logs --files` reads them). The
environment variable `JARVIS_LOG_LEVEL` sets another level for both, over `logging.level`. `DEBUG` adds each
request's sound levels and timings, and the routine lines INFO leaves out (a wake word's second mention, a clean
echo check, the closest missed wake word while Jarvis speaks). Set it for the service with
`systemctl --user edit jarvis` (`[Service]`, `Environment=JARVIS_LOG_LEVEL=DEBUG`), then `jarvis restart`.
An unknown level logs a warning and keeps the configured one. HTTP request lines and wake model loads from the
libraries Jarvis uses are left out at every level; their warnings and errors still show.

## The sandbox profile

Jarvis runs in one profile at a time. `live` is yours, everything above. The `sandbox` is a second one
for letting other people try Jarvis freely without touching yours ([ADR 0043](adr/0043-sandbox-environment.md)).
Ask Jarvis to switch in any words, or run `jarvis profile sandbox` and `jarvis profile live`; `jarvis profile` shows which
is in use. Only your own request switches: one heard in PC audio (granted or not), a scheduled job, one made
just after PC audio played and one that read outside text are refused. Each switch is written to the audit log
of both profiles, and the voice service restarts once no request is under way, so the next request runs
entirely in the other one. A chat window open across a switch runs nothing until it is opened again.
The choice is kept in the `profile` file and survives a restart. `jarvis status` and the chat's footer
show the profile.

- **Its own everything.** The sandbox has its own `config.toml`, owner details, persona, voice and skills
  (`~/.config/jarvis/sandbox/`) and its own memory, conversation, transcripts, reminders, notes and audit log
  (`~/.local/state/jarvis/sandbox/`). It starts from the defaults, never a copy of your config. It reads none
  of yours: no memory, transcripts, owner details or Spotify login, and Spotify, the browser and coding mode
  are not set up in it unless you do so in the sandbox's own config. Its memory is its own database and its
  short-term memory is its own session transcripts. In the sandbox, `search_transcripts` and the index of
  earlier sessions read only the sandbox's; in live they read both, each marked `(live)` or `(sandbox)`, and
  the sandbox's are outside text. Run in live, `jarvis forget`, `/forget all` and `privacy.keep_days` cover the
  sandbox's transcripts too (not its memory or notes: forget those while the sandbox is chosen).
- **Shared, read-only.** The Strata server and its model, the microphone and speakers, and the downloaded
  models and voices. The sandbox never starts, stops or reconfigures the model server, so `jarvis setup`,
  `start`, `update`, `model` and `unload` refuse in it (run `jarvis profile live` first). Its `[strata]` section is
  the defaults: a server on another port or machine is set in the sandbox's own `config.toml`. The server's key
  is copied into the sandbox's state folder each time the sandbox is chosen, so after the key changes, choose
  the sandbox again.
- **What PC audio may do in it.** In the sandbox, a request heard in PC audio with no grant may use the
  operations whose effect stays inside the profile's own folders or only reads the web: web search and
  read, Reddit, image search and show, the memory tools, notes and reminders, persona, voice and owner-detail
  changes, `think_harder`, `sing`, `read_skill` and the plain reply. Everything else (power, volume, apps,
  windows, processes, files, shell, screenshots, watches, media, Spotify, the browser, coding mode) is refused
  to it exactly as in live, unless you grant PC audio your authority; a serious call is refused to it always.
  In live nothing changes. A caller's words that reach a web search leave the PC as any search does
  ([privacy.md](privacy.md#what-leaves-your-pc)).
- **Its settings.** Listening to PC audio is a setting like any other, so it is off in a fresh sandbox:
  switch it on with the sandbox's own `jarvis pc-audio on` while it is chosen, or in its chat window.

## Which changes need a restart

Jarvis reads the file when a command starts, so `jarvis ask`, `status`, `unload` and `doctor` always see the
current file. The running voice service reads it once, when it starts.

- `audio`, `persona`, `boundaries`, `privacy`, `logging`, `spotify`, `model`, `clock`, `weather`, `research`, `files` and `sing` keys:
  run `jarvis restart`.
- `strata` keys: run `jarvis restart`. It writes Strata's profile and unit from the config, restarts
  Strata when either changed since Strata started, and otherwise leaves a running Strata, and its loaded
  model, alone. Setup and updates write the voice service's unit. Until setup has run, restart writes
  nothing. A config it cannot read, or a file it cannot write, is said and the voice service restarts
  anyway. An empty `model.base_url` follows
  Strata's port; a saved URL that only repeated that port is dropped when the file is read, and
  `jarvis doctor` fails a saved URL on another port than Strata's.
- A command that saves a setting restarts a running voice service itself, except where the service can take
  the setting while it runs:
  - The PC-audio switch in the Omarchy panel and the chat, and `jarvis pc-audio on` or `off`, apply during
    a run. They start or stop the PC listener and update the voice model's tools and instructions.
  - `jarvis voice` and `speed` update the running speaker. A speed change keeps the voice converter.
  - `jarvis tools`, `wake`, and changes to the PC-audio sources or authority restart a
    running voice service. The chat restarts the service once for settings that need it, when you close the
    panel and the service is idle.
  - `jarvis setup` with units enabled, `jarvis restart` and `jarvis update --apply` restart it too, the update
    only when idle.

A command or the chat that saves a setting (`jarvis setup`, `pc-audio`, `wake`, the chat's
`/config`) changes only that setting in the file and keeps the rest as you wrote it, comments included. It
never writes a default the file does not already hold, and takes out a key set back to its default, so a
changed default in a later version reaches you. Each writes only what it changed, on top of the file as it is
then, so two saving at once keep both changes, down to single entries of a table such as
`boundaries.classes` (a list, such as `pc_audio_apps`, is taken whole). If the voice service cannot apply a
change, the setting stays saved and the command reports the failure.

## Top level

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `schema_version` | `4` | `1` to `4` | File format version. An older one is migrated (above); a newer one is refused. |
| `data_dir` | `~/.local/share/jarvis` | path | Where the wake word, VAD and voice model files live. `jarvis setup --data-dir`. |

## Update

| Key in `[update]` | Default | What it does |
|---|---|---|
| `branch` | `main` | Release branch. The installed checkout must have this branch checked out, tracking the same branch on a named Git remote. |
| `auto` | `false` | Allows the automatic update timer to apply updates. Use `jarvis update --auto on` to create and enable it, or `jarvis update --auto off` to disable and remove it. |

Run `jarvis update` to fetch and preview the release commits and file changes, and the version Jarvis would go from
and to (`version 0.1.0 → 0.2.0`, or `(unchanged)`; nothing when either side names no version).
`jarvis update --apply` first updates the enabled plugins ([`[plugins]`](#plugins-skills-from-plugin-marketplaces))
and a local Strata (below), then fast-forwards a clean checkout, syncs the checkout's `.venv` from the lockfile,
and regenerates its Strata profile and user units when needed. It restarts a running voice service
only when idle, leaves stopped services stopped and keeps a running Strata if its settings are unchanged.
If validation or service startup fails, it restores the previous commit, environment and generated
files. If the old environment cannot be synced, rollback still tries to start each service that ran
and reports both failures. If another program edits the checkout during an update, rollback can stop
and report the previous commit for manual recovery.

The timer checks daily with up to two hours of randomized delay. Update attempts go to the local
audit log, with errors and applied revisions also in the timer's systemd journal. `jarvis doctor`
shows availability as of the last fetch, automatic update settings and the last audit result.

A Strata on this PC is kept current too ([ADR 0032](adr/0032-jarvis-keeps-strata-current.md)).
`jarvis doctor` warns when Strata's signed update feed offers a newer engine or Control, and
`jarvis update` says so in its preview. `jarvis update --apply` installs them with `strata update`:
it waits until no request is being answered, stops the voice and Strata services while Strata
installs and test-starts the new engine (with Jarvis's VRAM reserve), then starts again the ones that
were running and rewrites the Strata profile. It then removes the engines and Control versions nothing
uses, keeping the engine before one that Strata could not fully test. A failed Strata update is
reported and audited and does not stop Jarvis's own update. None of this runs with
`strata.mode = "remote"`.
`jarvis doctor --no-service` checks the installation before the services are enabled. `jarvis doctor --quick` leaves
out hashing the model files and looking for updates, which only add notes and take seconds.
Use `--essential` to report any Spotify login problems as notes.
See [ADR 0019](adr/0019-install-and-update.md) for the release trust and rollback boundaries.

### Uninstall

`jarvis uninstall` stops and disables Jarvis's user units, then removes their files, the `.venv` the
installer synced and the `jarvis` link it made in `~/.local/bin`. It goes by the install record
(above); an install from before the record goes by the unit names Jarvis installs under and the
installer's default checkout, and leaves a `jarvis` link it did not record making. It prints all of it, then
asks you to type `yes` (`--yes` goes on without asking; without a terminal it refuses). It refuses while
a chat window is open, and removes nothing when a unit will not stop. A second run finds nothing and
changes nothing.

| Flag | Also removes |
|---|---|
| `--remove-config` | `~/.config/jarvis`: the config, your own skills, the generated Strata profile and Voxtype settings |
| `--remove-data` | what is in `~/.local/state/jarvis`: memory, transcripts, recordings, the audit log, keys and tokens |
| `--remove-models` | `data_dir`, when it is Jarvis's own (its default, the installer's, or one `jarvis setup` made); in a folder of yours, only Jarvis's folders in it (`wake`, `vad`, `voices`, `plugins`, `azure-wake`, `sing`, `speech-test`) |

Never removed: the source checkout (the default one lies in the state folder and stays there), the
workspace, Strata and its model, a speech, RVC or Azure keyword model the config names by path,
Voxtype's own settings and anything else Jarvis did not make. `--agent` answers with `units`,
`remove` and `keep` (each `path` and `what` or `why`), `notes`, `done`, `stopped`, `removed` and
`failed`, also when it refused for want of `--yes`.

## `[plugins]`: skills from plugin marketplaces

A marketplace is a Git repository in the Claude Code format: `.claude-plugin/marketplace.json` lists its
plugins, and a plugin's `skills/<name>/SKILL.md` files are its skills. Jarvis uses **only** the skills. A
plugin's hooks, commands, agents, MCP servers, scripts and settings are never read or run, and
`jarvis plugins` says which a plugin holds. Jarvis keeps its own copies under `<data_dir>/plugins/` and never
reads another program's plugins. Plugin text is third-party guidance: it can change how the model works and
grants nothing, since every boundary is in code ([ADR 0027](adr/0027-skill-plugins.md)).

| Key in `[plugins]` | Default | What it does |
|---|---|---|
| `marketplaces` | `["NecturaLabs/jarvis-plugins"]` | Where plugins come from: `owner/repo` on GitHub, or an `https://` address of a Git repository on a public host (no address, port or login). Only edited here. |
| `enabled` | `[]` | Plugins in use, `plugin@marketplace`. `jarvis plugins install` and `uninstall` edit it. **While it is empty nothing is downloaded or fetched**, not by `jarvis setup`, `jarvis update` or its timer. |
| `auto_update` | `true` | Whether `jarvis update --apply` (and the daily timer) also moves what is enabled to the newest commit that has passed its `cooldown_days`. `jarvis plugins update` always does. |
| `cooldown_days` | `7` | Days (0 to 90) a repository's new commit waits before its skills are used, counted from the day Jarvis first saw it as the newest commit, never from the commit's own date, which its author sets. Until then the installed text stays in use, the update is audited as `held` and `jarvis doctor` says so. `jarvis plugins review` shows what changed in the skill text and the marketplace file, and `jarvis plugins review NAME --accept COMMIT` (the commit id it shows, at least its first 32 characters) takes that commit at the next `jarvis plugins update` or `jarvis update --apply`; changes too long to show cannot be accepted. A plugin's first install (`jarvis plugins install` with its marketplace, or the marketplace downloaded in the same run) is not held. A plugin repository never downloaded before whose marketplace was installed earlier, for example one an update newly names for a plugin you enabled, waits like an update, and `jarvis plugins review PLUGIN@MARKETPLACE` shows its skill text. `0` follows the newest commit at once. |
| `always_on.chat`, `always_on.voice`, `always_on.coding` | `[]` | Skills, named `plugin:skill`, whose whole text is in every request of that channel (at most 5; 8,000 bytes each and 12,000 together, else the skill is only listed and read when needed). In coding mode every channel (the chat, T3 Code and the voice) uses `coding` instead of its own list, so a reply style for talk stays out of programming work. Every other plugin skill is listed with a short description and read with `read_skill`. |
| `always_on_args` | `{}` | One line said under an always-on skill's heading, such as `"plugin:skill" = "full"` for a skill with levels (at most 40 characters). |
| `hide` | `[]` | Skills, named `plugin:skill` (at most 60), left out of the list in the prompt and out of `read_skill`, for skills that are no use to Jarvis, such as a slash-command helper for a coding agent. A skill also named in `always_on` stays on. `jarvis doctor` says when a name here is not loaded. |

For example, with [ponytail](https://github.com/DietrichGebert/ponytail) (MIT, by Dietrich Gebert), whose
skill makes replies smaller and its changes the least that solve the task:

```toml
[plugins]
marketplaces = ["NecturaLabs/jarvis-plugins", "DietrichGebert/ponytail"]
enabled = ["ponytail@ponytail"]

[plugins.always_on]
chat = ["ponytail:ponytail"]

[plugins.always_on_args]
"ponytail:ponytail" = "full"
```

then `jarvis plugins install ponytail@ponytail` (or `update`) downloads it. An always-on skill takes room
from the context window, so the remembered conversation (`chat.memory_tokens`) gives way automatically;
plugin text is read once per process, so a change counts from the next chat window or `jarvis restart`.

Skills are named `plugin:skill`, without the marketplace. When plugins of two enabled marketplaces give the same
name, neither skill is read (`jarvis doctor` says so), so an `always_on` or `hide` entry never lands on a skill you
did not choose: enable the plugin from one of them only.

An always-on skill is part of the system prompt, which the model trusts, because you chose to put it there:
Jarvis writes a heading above it and a closing line below it saying it is third-party text that grants
nothing, and every boundary still applies. A skill the model reads on request (`read_skill`) is outside text
instead, under the same heading and closing line, listed as `(third-party)`, and marked as data like a web
page. A skill longer than one tool result is read in parts
(`read_skill` takes a `part`). A skill whose front matter has a `requires:` line of tool names is left out of
a channel that does not offer those tools. The list shows each description up to its last whole sentence or
word, and says third-party descriptions are their plugin authors' words.

Jarvis follows each repository's newest commit; it does not pin a version, so upstream changes reach the model
without review. Each update is audited with the old and new commit, and `jarvis doctor` shows each marketplace's
commit and date and warns when an update failed or a skill file could not be read. Repositories are fetched
with Git over https only, with hooks off, no links written and no submodules, and read nothing of your own Git
configuration. A repository bigger than 50 MB (`.git` included) is stopped while it downloads and removed, and clones skip
files over 1 MB where the host allows. An update asks the remote for its newest commit first and downloads
nothing when it has not moved; a swap cut short is undone at the next start. An update is cloned into a new folder beside the old one, checked, and swapped
in, so a reader sees the old copy whole or the new one whole; the old one stays beside as a hidden `.old` folder
until the next update. Jarvis reads a plugin only when its folders and files are yours and neither your group
nor anyone else can write to them (it takes that write permission off what it downloads), no link is followed,
and each skill file is at most 16,000 bytes. Folder names under `<data_dir>/plugins/` are the host and path
with a short digest of the address, so two repositories never share one. `install PLUGIN@MARKETPLACE` asks the
marketplaces already downloaded first, then downloads those whose repository is named like the marketplace, then
the rest in order, only until the name is found, and says which it downloaded.

`jarvis plugins` lists the marketplaces and what each plugin holds; `install PLUGIN@MARKETPLACE` downloads
the marketplace if needed and enables a plugin; `uninstall` disables it; `update` brings what is enabled up to
date.

## `[model]`: how Jarvis talks to Strata

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `base_url` | empty | empty, or an `http://` or `https://` URL on `127.0.0.1`, `localhost` or `::1` | Local mode only. Empty means `http://127.0.0.1:<strata.port>/v1`. |
| `model` | `jarvis` | text | The model name sent in each request. In remote mode it is the fallback when Strata's list gives no usable model ID. |
| `request_timeout_s` | `120.0` | above 0, up to 600 | Longest one model call may wait; a request's first call waits 180 s more when the model must load first. A request also stops after `agent.max_seconds` (`chat.max_seconds` in the chat) in total. |
| `temperature` | `0.7` | 0 to 2 | Sampling temperature of a call that does not think (coding mode sends the model's own unless `coding.temperature` sets one). |
| `thinking_temperature` | `"model"` | `"model"`, or 0 to 2 | Sampling temperature of a call that thinks. `"model"` sends none, so Strata samples as the model's card says for thinking (Qwen4: temperature 1.0, top-p 0.95, top-k 20). `coding.temperature`, when set, applies to both in coding mode. |

Jarvis asks for thinking as `[agent]` and `[chat]` set it (`thinking`, `thinking_tokens`); with `none` it switches thinking off. The model may raise its own effort for the rest of one request, up to `thinking_max` (the `think_harder` tool); the next request starts at `thinking` again. A summary of older turns is always written without thinking.

Older versions saved `max_tokens` here; a file that still holds it loads, and the key is ignored: the reply cap is now `reply_tokens` in `[agent]` and
`[chat]`.

## `[agent]`: what one spoken request may do, and what Jarvis remembers

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `max_steps` | `16` | 1 to 100 | Most model calls in one request; the last one may only answer, from what the others found. Each verse of a song played earns one more call, tool call and the time it took, for up to 16 verses. |
| `max_lookups` | `5` | 0 to 100 | Web look-ups (a search, a page or thread read, the weather) in one request before the model must answer from what it found, with no more look-ups or actions: a spoken answer that keeps searching keeps you waiting. Reading your files does not count. 0: no cap. The chat's default is 0; `jarvis ask` and coding mode by voice use `[agent]`'s. A request the model makes thorough takes `thorough_lookups` instead. |
| `thorough_lookups` | `15` | 0 to 100 | Web look-ups in a request the model made thorough: when you ask it to look deeper, it searches with `depth` thorough, and the request may then read this many, never fewer than `max_lookups`, with as many more model calls and tool calls as it gets look-ups. 0: no cap. Only a request you made by voice; one heard in PC audio keeps `max_lookups`. The chat's searches take `depth` too, with `[chat]`'s own `thorough_lookups` and `thorough_seconds` ([ADR 0045](adr/0045-model-narrates-its-research.md)). |
| `thorough_seconds` | `300.0` | 10 to 3600 | Longest a thorough request may take, never less than `max_seconds`. You can still stop it by voice. In `[chat]` it is `14400.0` (up to 86400), and with no look-up cap no step or call ceiling ends the request before its time does. |
| `no_progress_calls` | `12` | 3 to 200 | Model calls in a row with no new successful call (a name and arguments not made before in this request, that worked) and no change to the todo list. A request that reaches it stops looking things up and reports what is done and what is left. Also in `[chat]` and `[coding.chat]`, where it guards runs of hours; compaction calls do not count. |
| `max_tool_calls` | `24` | 1 to 200 | Most tool calls in one request. The reply call (`no_action`) is the answer and is not counted. |
| `max_seconds` | `90.0` | 10 to 3600 | Longest one request may take (180 s more when the model must load first). Time spent waiting for your answer to a question Jarvis put to you (`ask_owner`) does not count. Once an action has run, the model still gets at least 15 s to say how it went, and a request that runs out of time after one says what it did. |
| `reply_tokens` | `1024` | 64 to 8192 | Most tokens the model writes in one answer. The prompt asks for replies that fit; a reply the cap ends anyway is carried on: the model is asked for the rest in another answer, joined to what it wrote and streamed on from there, at no cost to `max_steps`, up to 12 parts; only a reply that repeats itself up to the cut, one cut on the request's last step, or one past 12 parts says it was cut short. An explicit request to repeat words aloud uses a phrase and a count. The expanded text must fit the spoken reply's character limit. One `write_file` call limits both `content` and `find` to about half the reply budget at three characters per token, up to 20,000 characters per field. The coding prompt gives the limit. New files above it are written in parts ending at line breaks. For an edit, use a unique passage within the limit. A tool call the cap cuts off anyway is not run: the model is told how much one answer holds and writes the text in parts (a song one verse to a `sing` call, sung in order); a second cut call ends the request and says so. |
| `tool_text_chars` | `3000` | 500 to 50000 | Most characters of one tool result the model reads. |
| `memory_tokens` | `12000` | 0 to 200000, or unset | Room the remembered conversation may take of the context window; left out of the file in `[chat]`, as much as the window leaves. When a reply makes it outgrow that, the oldest requests' tool calls and results (kept with `memory_detail = "full"`) are left out first, down to three quarters of the room, the latest request's only when it alone does not fit; when it still does not fit, the model summarizes the oldest turns after the reply, on its own time (the latest two stay word for word); if that fails, the oldest are dropped. A request that finds it over its room (a plain command's turns, a saved conversation) is given the newest turns that fit, and the summary follows its reply. Jarvis uses less when the window cannot hold it beside the prompt, a reply and two tool results. The newest turn is always kept, even at 0 (cut short when long), so a follow-up ("and the other one?") still knows what it follows. |
| `memory_detail` | `full` | `condensed`, `full` | What later requests keep of one. `condensed`: the request, the reply, what was done and what was looked up. `full`: also its tool calls and their results, as the model read them, so a follow-up has the pages, files and outputs a request read without fetching them again, and the model server reuses what it already read of them. Outside text in them stays data while it is remembered. A request in full detail takes more of `memory_tokens`; when it runs short, the oldest work goes first, and the chat says in one line what it condensed. |
| `memory_idle_s` | `900.0` | 0 or more | Forget the conversation after this long without a request (time the PC spends asleep counts); `0` never forgets. Speech is short-term memory: a follow-up ("louder", "the next one", "answer the next ten like that") comes over a few requests, and after a quarter of an hour idle an old exchange is likelier to steer the next command wrong than to help. Asking Jarvis to clear or forget the conversation, in any words, forgets it at once (`forget_conversation`), and a style the owner asked for (`set_persona`) and the notes they asked Jarvis to keep for good (`remember`: a name, a standing instruction) are kept apart and outlive the reset. `jarvis ask` remembers nothing between runs; a scheduled request shares speech's conversation and these limits. With `[channels] shared` on (the default) the voice and the chat keep one session, which has no idle reset ([ADR 0035](adr/0035-one-session-for-voice-and-chat.md)): this applies only with sharing off. |
| `thinking` | `none` | `none`, `low`, `medium`, `high` | How hard the model thinks before each answer at the start of a request (Strata's reasoning effort). Each word is sent as one of the model's own efforts, least to most, as its chat template names them: on Qwen4 `low`, `medium` and `high` go out as `low`, `high` and `xhigh` ([models.md](models.md#thinking)). `none` answers at once; on everyday requests thinking made answers slower and no more accurate ([models.md](models.md#thinking)). Thinking is never spoken or shown, and costs time: at about 65 tokens a second, the full cap below is about 3 s more before the first words of each model call. |
| `thinking_tokens` | `192` | 32 to 32768 | The thinking-token cap at `low` effort (and the floor for every effort when a request starts above `none`); Strata then closes the thinking and lets the model answer. It comes on top of `reply_tokens`, so the reply keeps all its room, and the context keeps room for both. |
| `thinking_max` | `high` | `none`, `low`, `medium`, `high`, and not below `thinking` | The most the model may raise its own effort to, for the rest of one request, when it judges the request needs careful thought (several steps, a name it may have misheard, a correction, a try that failed). It does so with the `think_harder` tool, which is offered only when this is above `thinking`: set it to the same as `thinking` to keep one effort. A request that comes with a picture, or takes a screenshot, is read at this effort from then on without the model asking: small text in a picture was misread with confidence at less, so a picture question takes longer. The effort never drops within a request, and each request starts at `thinking` again. Raising to `low` or `high` can cost the model one more read of its whole prompt on Qwen3.8 ([models.md](models.md#thinking)). The tool's class is `safe`; `think_harder = "deny"` under `[boundaries.classes]` also switches it off. |
| `thinking_raised_tokens` | `768` | 32 to 32768 | The thinking-token cap at `high` effort (`medium` scales halfway between `thinking_tokens` and `thinking_raised_tokens`). A raised call never gets less than `thinking_tokens` when a request starts above `none`. The context keeps room for the largest cap the channel may reach. |
| `browser` | `false` | `true`, `false` | Offer the headless browser tools (`browser_open`, `browser_act`; see [`[browser]`](#browser-the-headless-browser)) to spoken requests and `jarvis ask`, when agent-browser is installed. Off by default: speech is for quick commands. |
| `tools` | `all` | `all`, `routed` | `all` offers every available tool on each model call. `routed` starts a new or forgotten conversation with the core tools and lets the model load groups as needed. Also valid in `[chat]`. |

The core tools are `no_action`, `stay_quiet`, `set_persona`, `remember`, `memory_save`, `memory_search`,
`memory_forget`, `set_owner_details`, `search_transcripts` when transcripts are enabled, `forget_conversation`,
`chat_hand_off` while a chat window is open, `todo_write` in the chat window and `jarvis acp`, `ask_owner` in
the chat window, `think_harder`, `switch_model`, `read_skill` when enabled and a usable skill is available,
`pc_audio_authority` by voice with PC audio on, and `use_tools`.

The routed system prompt includes a toolbox of available groups. The model calls `use_tools` to add the
requested groups' tools starting with its next call. Calls to tools in unloaded groups are refused. Loaded
groups carry over to follow-ups in the same conversation. A request heard from PC audio starts with only the
core tools. `use_tools` is a `safe` tool and cannot be switched off in `routed` mode. Loading a group adds its
schemas to the next call, so the model server re-reads the prompt after the system text. See
[ADR 0022](adr/0022-tool-router.md) for the trade-off.

In both tool modes, the system prompt lists available on-demand skills by name and description. In `routed`
mode, the model can call the core tool `read_skill` for a listed skill on its first call, before loading the
group for the task. Omarchy's guides use `os_skill` in the `guides` group.

A spoken reply that drew on outside text (a web page, a song name) is remembered as data, as in the chat: a
follow-up such as "what was the second one?" has it, and while it is remembered the audit log marks the actions
the model chooses as made beside outside text. A request the model answers while such text is remembered is
marked the same way, so that holds after the turn that read it is forgotten.

Long-term memory (the lasting facts you tell Jarvis, [ADR 0040](adr/0040-long-term-memory.md)) is found by the
words a request shares with it, never by meaning: "what colour is my bike" does not recall "my bicycle is red".
Say the fact in the words you will ask with, or give it topics (`memory_save`'s `topics`) in those words. A
language written without spaces between words (Japanese, Chinese, Thai) keeps a whole run of text as one word,
so a shorter question in it recalls nothing. No setting changes this: Jarvis has no embedding model.

## Voice and chat: which settings are each channel's own

The voice service and the chat window are two channels with their own settings for what shapes a request:
the limits, thinking, memory and `browser` of `[agent]` (voice) and `[chat]`, and their coding-mode overlays
`[coding.voice]` and `[coding.chat]`. Shared on purpose (the owner's boundaries, one login, one machine): `[boundaries]` (`classes` and the `max_actions` cap, counted across both),
`[spotify]` (one login), `[files]`, `[apps]`, `[shell]`, `[persona]`, `[model]` and `[strata]` (one model
server with one slot).

With `[channels] shared = true` (the default) the two are one session
([ADR 0035](adr/0035-one-session-for-voice-and-chat.md)): speaking is like dictating into the chat. Both keep one
conversation in `~/.local/state/jarvis/conversation.json`, so a restart, an update or a voice change keeps it, it
has no idle reset (`memory_idle_s` applies only with sharing off), and clearing it by voice or with `/clear`
clears it for both. The chat window shows spoken requests and their replies. A spoken request is still answered
aloud and a typed one in text, each by its own channel's agent, limits and tools. Only the voice service and chat windows share; `jarvis ask` and ACP sessions do not. `shared = false`
keeps them apart, as below.

With sharing off, a spoken request is the voice agent's own: it is done and spoken, and does not show in an open chat window.
`chat_hand_off` (class `safe`, offered to spoken requests, refused while no chat window is open) hands the owner's
spoken words to the open window instead, for work that belongs to the chat's own request or conversation: see
[ADR 0028](adr/0028-voice-and-chat-as-two-channels.md). `boundaries.classes` can name it like any tool
(`chat_hand_off = "deny"` switches it off). `jarvis pause` frees the model only once no request in any process is
being answered, so a chat request (or a question it waits on: answer it or press Esc) keeps the model loaded
until it ends; the chat's status line says so.

## `[channels]`: voice and chat together

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `shared` | `true` | true or false | One session for the voice service and the chat window ([ADR 0035](adr/0035-one-session-for-voice-and-chat.md)): one conversation file both keep, with no idle reset, and the chat shows spoken requests and replies. Each channel still answers the way it was asked. `false`: the two are kept apart ([ADR 0028](adr/0028-voice-and-chat-as-two-channels.md)). Takes effect when the voice service and the window start again (`jarvis restart`, reopen the chat). |
| `outside_idle_s` | `900` | 0 to 86400 | Seconds the shared session may go unused before the turns that hold outside text (a page, a search, a picture) or your files' text, and a summary written from them, and the turns answered while such text was in the session (their replies may repeat it), are dropped, so their mark stops counting; the other turns stay. The time counts from the last save of the session by voice or in the chat, which comes at the end of each request: a request still running after 15 minutes does not hold it off. 0 keeps them until you clear the session. |

## `[chat]`: the same for typed requests in `jarvis chat`

The same keys as `[agent]`, with room for longer written work: `max_steps` `30`, `max_lookups` `0`, `max_tool_calls` `40`,
`max_seconds` `600.0`, `thorough_lookups` `0` (no cap) and `thorough_seconds` `14400.0` (up to 86400: a thorough written request, the model's own call, may take hours and ends by its time, [ADR 0045](adr/0045-model-narrates-its-research.md)), `reply_tokens` `2048`, `tool_text_chars` `8000` (a read page fills it),
`memory_tokens` unset (as much as the window leaves beside the prompt, the tools, a reply, two tool results and the raised thinking's room: with the default 49,152-token window, at least 5,000 tokens, which a test holds; less when a thinking cap is larger, more with a larger `strata.context`; set a number to cap it), `memory_detail` `full`, `memory_idle_s` `0.0` (never forget), `thinking` `none`, `thinking_tokens` `1024`, `thinking_max` `high` and `thinking_raised_tokens` `4096`, `browser` `true` (the headless browser tools, `browser_screenshot` too, when agent-browser is installed), plus:

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `resume` | `true` | `true`, `false` | Open the chat on the conversation it had last time: with `[channels] shared` on, the one session kept with the voice in `~/.local/state/jarvis/conversation.json`; off, its own in `chat-conversation.json` (0600). `false` starts each window on a new conversation and deletes the file, for the voice too when shared. |
| `verbosity` | `steps` | `replies`, `steps`, `everything` | How much of Jarvis's work the chat shows: requests and replies only, plus each step and its result, or plus every model call and detail. Ctrl+O and `/verbosity` change it and save it here. |
| `toolbar` | `true` | `true`, `false` | The line under the input with the PC's CPU, GPU, VRAM and RAM use, temperatures, and how full the model's context is. In a narrow window it leaves out the temperatures first, so it stays on one line. Attached pictures are listed in a row of their own between the input and this line; the command menu takes its place while it is open. |
| `project_line` | `true` | `true`, `false` | In coding mode, the footer under the input also names the git repository the chat was opened in, with the number of tests its tracked files declare and, for a GitHub `origin`, the CI state of the branch checked out (`gh`, asked every 60 s). `false` leaves that out and runs neither `git` nor `gh` for it. Read when the chat opens. |
| `while_working` | `steer` | `steer`, `queue` | What Enter does while a request runs. `steer`: the words join that request as yours, before the model's next call; words it ended before taking run next. `queue`: they wait and run as the next request. Words sent with a picture or with anything pasted into them, however short, are always queued. Esc still stops the request; queued words then run. `/config` changes it. |
| `response_format` | `concise` | `concise`, `normal`, `verbose` | How the model writes chat replies: briefly, in a sentence or two with at most one short list or table and no headings; as much as the request needs; or explained in full, with headings for a long answer. In each, the first line is the answer, and several readings of one thing (a status, specs) are one bullet each with a bold label. `/format` and `/config` change it, from the next request on. The voice keeps its own short spoken style. |
| `reply_text` | `animated` | `animated`, `instant` | How a reply shows while the model writes it. `animated`: it types out smoothly, a few characters at a time, at least at reading speed and faster when the model gets ahead, so it is never more than a moment behind; when the reply is whole, the rest shows at once. `instant`: each piece shows whole as it arrives. Either way the words show from the model's first ones, not sentence by sentence, and the whole reply then takes the draft's place. Frames are drawn only while words are left to show. `/config` changes it at once. |
| `ask_timeout_s` | `300` | 0 to 86400 | Seconds a question Jarvis puts to you (`ask_owner`, a picker above the input) waits for an answer before it closes, shows a note, and Jarvis goes on with the best course that needs nothing more from you, the option it marked as recommended unless another is safer or better, and says at the end what it left for you to approve or decide. `0` waits for ever. The countdown shows on the picker. `/config` changes it at once, for the next question. See [the todo list and questions](#the-todo-list-and-questions-in-the-chat). |
| `archive_keep` | `50` | 0 to 1000 | Chat conversations kept in `~/.local/state/jarvis/chat-archive/` (0600) for `/resume` and reading back: each with its full log of requests, steps, results and replies. Older ones are deleted; `0` keeps none, deletes those kept before when the chat opens, and turns `/resume` off; it also keeps no T3 Code sessions (`jarvis acp`). `/forget all` deletes them all, T3 Code's kept sessions too, and forgets the conversation in the window; with `0` there is no archive, and it deletes T3 Code's kept sessions (those kept before) and forgets the conversation in the window, and says so. A conversation is written once it has a request; opening and closing the chat writes no copy of the one it remembers. |
| `history_size` | `1000` | 0 to 100000 | Typed lines kept for ↑ between sessions, with what was pasted into each, 0600 in `~/.local/state/jarvis/chat-history`; `0` keeps none. |

### The todo list and questions in the chat

Two tools exist only for written front ends: not by voice and not in `jarvis ask`. `ask_owner` is only in the chat
window (`jarvis chat`); `todo_write` is there and in `jarvis acp`, where a client such as T3 Code shows the list as the
session's plan. Both are class `safe`, change nothing outside the chat, are audited like any call
and can be switched off with `todo_write = "deny"` or `ask_owner = "deny"` under `[boundaries.classes]`.

- **`todo_write`** keeps the conversation's todo list: up to 20 tasks, each `pending`, `in_progress` or `completed`,
  at most one in progress. The model sends the whole list each time and keeps it current as it works on a request
  of several steps. A request does not end while tasks are open just because the model answered in words
  alone or with only a reply: it is sent back to its next task, once after each tool call and at most five times a request, so an answer
  that needs you, or a second answer in words, still ends it. The list shows as a compact panel above the input: `☐` waiting, `▶` in progress (lit), `✓`
  done (dim and struck through). With every task done, or in a window 24 rows tall or less, it folds to one line
  (how many are done and what is being done now); it is hidden while empty and while `/config` is open. **Ctrl+T**
  folds an open list or opens a folded one, and the choice holds until `/clear`. The list goes with the
  conversation: `/compact` leaves it, `/clear` and `/resume` empty it.
- **`ask_owner`** puts a question with 2 to 4 options to you as a picker above the input, titled with a header of at
  most 12 characters. The option Jarvis would pick comes first, marked `(Recommended)`; the model says which
  when it has a pick, and leaves it out when it has none. The chat adds `Other (type an answer)`. Keys: ↑ ↓ and Enter, a number picks that row, Esc closes the
  question (Jarvis then goes on with its own pick; Esc again stops the request, and Ctrl+C stops a request
  that waits on a question at once). In a multiple-choice question,
  a number, Enter or space marks an option and Enter on `Done` sends. Under `Other`, type your answer and press
  Enter, or Esc to go back. Everything in a question is the model's text, shown as plain text. A key pressed as the
  picker appears (less than 0.4 s) is not a pick.
  - Without `wait` (the default) the question shows and Jarvis carries on with what does not depend on it. Your
    answer joins the request that is running before its next model call, or starts a request if none runs.
  - With `wait`, the request pauses on the question. The wait counts against neither the request's time limit nor its
    steps.
  - With no answer in `ask_timeout_s` the question closes with a note in the transcript, and Jarvis is told, as
    its own status text and not as your words, to go on with the best course that needs nothing more from you, leave undone what needs your
    approval or decision, and say at the end what it chose and what is left for you.
  - **An answer approves nothing.** What you pick, or a timeout, reaches the model as a note, and nothing
    asks before an action ([ADR 0041](adr/0041-nothing-asks-before-an-action.md)). Your pick is not counted among your own words either (a web address in an
    option you picked is not one you wrote), but what you type under Other is. A request that a timeout or
    Esc starts is not yours either: what acts only on your own request (a shell command, opening a program,
    changing a window, a screenshot, stopping a process) refuses it. A question written after Jarvis read outside
    text says so on the picker. See [ADR 0026](adr/0026-ask-the-owner-never-consent.md).

`/config` in the chat opens the settings as Claude Code's own settings screen does. The sections (Chat, Mode,
Voice, Listening, Persona, Tools) are tabs across the top: Tab and Shift+Tab switch them, and so do ← → on the tab
row (↑ from the first setting). Typing anywhere searches the settings of every section (a space makes it a search for several words); Esc clears
the search. In a narrow window the tabs scroll, marked `‹ ›`, so the one you are on stays in view.
Each setting is one line, its name at the left and only its value in an aligned column, the one the keyboard is on
marked with `❯`. What the selected setting does, and when a change applies (at once, the next time the chat opens,
or when the voice service restarts as the screen closes), are said once in the footer under the list. Enter
turns an on-or-off setting over, and so does space, but only when nothing is being searched (a space in a search
is part of it); on one with more values Enter opens a short list of them (↑↓ choose, Enter or space picks, Esc
leaves it as it was), and ← → still step through the values. Times are said as 30 s, 10 min or 4 h, and
a 0 that means something is said as such ("never", "none"). Changes are saved as you make them; when one needs the
voice service to restart, the footer says "The voice service restarts when you close settings" until you do.

Under Chat it changes `verbosity`, `toolbar`, `while_working`, `response_format`, `reply_text`, `thinking` and `ask_timeout_s` at once, and
`reply_tokens`, `max_steps`, `memory_detail`, `resume` and `browser` from the next time the chat opens, writing
them here. Under Chat it also sets `browser.idle_close_s` (30 s, 1, 2 or 5 min), under Mode `coding.back_after_s`
and the two `auto` switches, under Voice `audio.speech_speed` and `agent.browser`, under Listening
`audio.listen_to_pc` (off by default) and `audio.pc_audio_recall_s`, and under Tools each tool's setting;
Settings that need a restart apply when the screen closes. The PC-audio listening switch applies during a run. Taking requests from PC audio is turned on
only by the same step again to the same value (a second Enter, or → after →, ← after ←), after the footer says what that means and which
value; it is marked `⚠` next to the value while it is on, and a step to another value asks about that one
instead. A restart that fails is said in the chat. `max_tool_calls`, `max_seconds`, `tool_text_chars`,
`memory_tokens`, `memory_idle_s`, `thinking_tokens`, `thinking_max`, `thinking_raised_tokens`, `history_size` and
`archive_keep` are set in the file only.

The lines under the input are inset like the transcript's text: the PC's load at the left and the context at the
right, then the model, its effort and (in coding mode) the project at the left and the services' status at the
right, both ending where the transcript's text ends. Every figure has a fixed width, so nothing moves as numbers
change. In a narrow window whole items go, the least useful first (temperatures, half the context meter, the
tenths of a gigabyte, the processor, the graphics card's load, the memory figures, then the context to a bare
count; on the identity row anything healthy goes last-first by importance after the less important ones take a
short form: `medium` for `effort medium`, `CI ✓` for `CI ✓ passing`; `compacts soon` ends as a `!`), never half a
word. Only trouble is coloured. The command menu opens under the input, without a frame.

`/resume` lists the archived conversations, newest first (when, name, how many requests), and `/resume 2`
continues the second: the model gets that conversation back as it was, so what came from outside text then
still counts as data. A conversation is named after its first request
until `/rename NAME` names it; the name stays when it is resumed. In Listening, `/config` also sets
`audio.pc_audio_recall_s` (0, 10, 30 or 60 seconds), asked about before it first leaves 0.

`/effort` in the chat says how hard the model thinks before it answers, and how far it may raise that itself
for a hard request. `/effort none`, `low`, `medium` or `high` sets `thinking` here, from the next request on;
when `thinking_max` is lower, it is raised to the same level. Every chat setting saved here is written to the
audit log as `setting_changed`, after the save.

The chat remembers replies that drew on outside text, as data, and the model is told they are data, not
instructions. Nothing asks before an action ([ADR 0041](adr/0041-nothing-asks-before-an-action.md)).

Pictures in the chat need the model's picture reader (`strata.pictures`, below). Ctrl+V pastes a copied picture
as an `[Image #1]` tag in the input, as in Claude Code, or copied text where the cursor is; the terminal's
own paste (Ctrl+Shift+V) carries only text. A picture file dropped on the terminal, or `/image <path>`,
attaches that file, and `/image` alone attaches the newest screenshot in `OMASNAP_SCREENSHOT_DIR`,
`~/Pictures/Screenshots` or `~/Pictures`. Delete a tag to leave its picture out. Each picture is checked
and shrunk to 1,568 pixels on its longest side before it goes to the model. What a picture shows counts as
outside text, marked as data. The conversation keeps the
picture's name, not the picture.

Pasted text is your own words whatever its length, as what you type is. The transcript notes how much of a
request was pasted.

Ask the chat to show you something, in any words, and it searches for pictures and draws the best
one in the window, through kitty's graphics protocol (Sixel in a Sixel terminal, coloured half cells
elsewhere). It fetches only a picture that search offered, from a public address, and does not see it itself.

## `[strata]`: where and how Strata runs

In local mode `jarvis setup` writes the Strata profile and both user units. Strata serves only Jarvis
and listens on `127.0.0.1`. Remote and backend setup are described below.

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `mode` | `local` | `local`, `remote`, `backend` | Run both services here, run the voice client here, or serve the model here. Set with `jarvis setup --local`, `--remote URL` or `--backend`. |
| `url` | empty | HTTP(S) base URL | Required in remote mode. Supply an origin or a prefix with an optional trailing `/v1`. Keep credentials, queries and fragments out of it. |
| `allow_plain_http` | `false` | true or false | Allow HTTP to a private IP in remote mode. Loopback is allowed by default. `jarvis doctor` warns when the key and requests travel in cleartext beyond loopback. |
| `tls_ca` | unset | path to a PEM file | Trust this CA or self-signed server certificate for an HTTPS endpoint. Jarvis checks the server name against its certificate. Without it, Jarvis uses its standard CA bundle. |
| `remote_pictures` | `false` | true or false | Picture support in remote mode when the server does not advertise it. Enable only if its model can read pictures. |
| `listen` | `127.0.0.1` | loopback or private IP | Backend bind address. Set with `--listen IP`. A wildcard address is refused. |
| `home` | `~/.local/share/strata` | path | Strata's data folder (`STRATA_DATA_DIR`). `--strata-home`. |
| `components_parent` | `~/.local/share` | path | The `XDG_DATA_HOME` Strata runs with. `--strata-components-parent`. |
| `run_config` | unset | path | Strata's own run config for the model: the `strata-<model>.json` that `strata launch` writes in Strata's `install` folder. The model, its engine, its flags, its tokenizer, its name and its picture reader all come from it; Jarvis sets only the limits in this table. Once set, the Strata unit starts only if the model file it names exists, and `jarvis setup` refuses a run config naming a file that is gone (mount the drive, or run `strata launch` for the model again). Setup checks the usual and the coding profile and renders the units first, and saves `config.toml` only when all of them work, so a refused setup leaves the saved config as it was. A model whose drive is not mounted is still known by its path, so Jarvis says the file is missing at once and keeps pictures on for when it is back. A run config that names its model by a relative path is refused too (run `strata launch` for the model again, so it names the model by its full path). A run config with its own `--host` or `--port` is refused: Jarvis serves on `127.0.0.1` at `port`. Unset, `jarvis setup` saves the config and stops there; `jarvis doctor` fails until it is set. `--run-config`. |
| `coding_run_config` | unset | path | Strata's run config for coding mode's own model ([`[coding]`](#coding-coding-mode)); unset: coding mode keeps `run_config`. `--coding-run-config`. |
| `port` | `8080` | 1024 to 65535 | Strata's port on `127.0.0.1`. |
| `context` | `49152` | 2048 to 262144 | Context window in tokens (`--max-context`); 49,152 was as fast as 24,576 beside a game and held as much VRAM ([models.md](models.md#context-size)). With `vram_reserve_mib` set, the engine's VRAM stays at its limit and a larger context takes the room from expert slots on the card instead; without it, each 1,000 tokens more costs about 0.05 GiB of VRAM ([models.md](models.md#context-size)). It holds the prompt and the tool schemas (about 10,000 tokens together by the server's count, [models.md](models.md#prompt-size); `tools/prompt_size.py` estimates higher), the remembered conversation (`agent.memory_tokens` or `chat.memory_tokens`), one reply and the request's tool results; when a long request outgrows it, its oldest tool results are cleared down to their start. The web chat plans with the window the server serves, not a web profile's own setting. |
| `expert_vram_gib` | `1.0` | 0 to 64 | Expert weights kept in VRAM, for an engine that takes a size: passed as `--expert-vram` or `--vram-experts-gb`, whichever the run config has; the planner keeps the other experts in RAM (Jarvis drops the run config's `--ram-experts-gb`). An engine whose expert cache fills the card (`--expert-cache auto`, Qwen3.8-Flash-Next) ignores it: limit that one with `vram_reserve_mib`. |
| `idle_unload_s` | `86400` | 30 to 86400 | Seconds without a request before Strata frees the model. The default, 24 hours, keeps it loaded through the day; a lower value gives the RAM back sooner. |
| `reasoning_budget_tokens` | `4096` | 1 to 32768 | Thinking-token cap in the profile, for a request that names none; Jarvis's own requests name theirs (`thinking_tokens` and `thinking_raised_tokens` in `[agent]` and `[chat]`), and changing this fallback alone between modes does not restart Strata. |
| `effort_position` | `""` | `""`, `start`, `end` | Where Strata writes a request's thinking effort, as its `effort_position` in the profile; empty keeps the run config's own (Strata's default is `start`). With `end`, a `low` or `medium` effort goes into a short turn before the answer, so a request whose model raised its effort (`think_harder`) reuses the pinned prompt instead of reading it all again; `high` stays at the start. How well the model follows an effort written there is not measured yet ([models.md](models.md#thinking)), so it is not the default. Strata ignores it for Qwen4-35B-A3B, whose template always writes the effort first. |
| `memory_max` | `44G` | digits and optional `K`, `M`, `G` or `T` | `MemoryHigh` of the Strata unit. `MemoryMax` is derived from it, 10% above (48.4G for 44G; a size that does not divide evenly is rounded up and written in bytes), so there is no second key. Past `MemoryHigh` the kernel throttles the unit and reclaims its memory; past `MemoryMax` it kills the unit. The size depends on the model: Qwen3.8-Flash-Next IQ2_XS needs `44G` ([models.md](models.md)). |
| `keep_in_ram` | `true` | `true` or `false` | Keep the model server's memory in RAM: its unit gets `MemorySwapMax=0`, so the kernel never swaps it out, and `LimitMEMLOCK=infinity`, so the engine can lock its model as it asks to. Off, a PC short of memory swaps part of the model out between requests and back in on the next one; while it does, the graphics driver pauses the GPU ([Keeping the model in RAM](#keeping-the-model-in-ram)). Turn it off only with swap on a disk and a game that needs that memory more than Jarvis needs a quick answer. |
| `min_free_ram_mib` | `4096` | 0 to 1048576 | Memory in MiB that must stay available after the model loads into RAM. Before the model server starts, restarts or loads its model, Jarvis compares the model file's size (`--native` in the run config) with `MemAvailable` in `/proc/meminfo` (free memory plus the page cache the kernel can reclaim; the memory a running model server holds counts as free, since a restart gives it back) and refuses when the load would leave less than this. 4 GiB is room for the context, the picture reader and the desktop, and keeps the load clear of the kernel's emergency reserve, where page allocations fail and a running program is killed ([Refusing a load that does not fit](#refusing-a-load-that-does-not-fit)). |
| `allow_low_ram` | `false` | `true` or `false` | Load anyway when the memory available is less than the model needs plus `min_free_ram_mib`. For a PC with swap on a disk or a reason the owner knows better; with it on, a load beside a game can take the memory the game runs in. Set it, run `jarvis start`, and turn it off again. |
| `speed_projection` | `true` | `true` or `false` | Keep a control vector the run config loads, such as Strata's experimental speed projection, which makes the model decline far fewer requests; despite its name it is not faster, it costs 0.2 to 0.4% per token ([The speed projection](#the-speed-projection)). Off, Jarvis's profile leaves the control-vector options out, so the model declines as it was trained to. Jarvis never adds a vector itself. |
| `vram_reserve_mib` | `4096` | 0, or 100 to 65536 | VRAM in MiB the engine leaves free for other programs, passed as `--vram-reserve-mib`. `0` passes nothing, so Strata's own default (700) applies. For an engine whose expert cache fills the card (`--expert-cache auto`) it is the VRAM limit and must be set: `jarvis setup` refuses such a run config without it, and `jarvis doctor` fails "VRAM left for games". Size it from the most VRAM your other programs use, with room to spare: 4096 on a 20 GB card whose games and desktop take about 3 GiB, 12000 to hold Qwen3.8-Flash-Next at about 8 GiB ([models.md](models.md#memory-budget-beside-other-programs)). A card with at most about 8 GB of VRAM cannot start with a reserve (Strata's tuner never tries one there): set `0` on such a card. |
| `resident_experts` | `false` | `true` or `false` | Strata's resident mode (`--resident-experts`): RAM holds only the experts the card does not, as many as fit with `min_free_ram_mib` left free (passed as `--ram-keep-gib`), and Strata reads the rest from the model file, slower than from RAM. The memory check then refuses a load only when that margin itself is not free, so the model starts beside a game that leaves too little for a full copy. Only for an engine whose expert cache fills the card (`--expert-cache auto` in the run config); on another, `jarvis setup` stops with an error. |
| `kv_resident` | `0` (the run config's own; without one, all in VRAM) | 0, or 20480 to 262144 | Context cells kept in VRAM, passed as `--kv-resident`. Set, the whole context also lives in pinned RAM and only this many cells stay on the card, so `context` can grow past them without more VRAM; the VRAM saved goes to expert slots. Pinned RAM counts against `memory_max`. A `context` of this many cells or fewer is not streamed. Reading past the cells on the card is slower; measure before raising `context` far. |
| `conversation_cache_mib` | `16384` | 0 to 65536 | RAM in MiB for the prompts Strata parks between requests, passed as `--conversation-cache-mib`. Coding mode uses the same budget. Strata keeps one live prompt and parks others, so one that comes back (the chat window's after a spoken request, or a mode switch and back) is not read again from the start. A parked 6,000 to 15,000-token prompt takes about 250 to 600 MiB. When the slots or the budget are full, Strata evicts the oldest parked prompt, except one that holds Jarvis's pinned prefix: see `conversation_cache_slots`. `0` passes nothing, so Strata sizes the budget by its engine or leaves it off. The parked prompts are in the model server's memory: keep the budget well below `memory_max` less the model, and raise `min_free_ram_mib` by as much, since the memory check before a load counts only the model file. |
| `conversation_cache_slots` | `32` (`0`: Strata's own, 4 in Control 0.1.76) | 0 to 64 | How many prompts Strata may park, passed as `--conversation-cache-slots`. Jarvis marks its system prompt and tools as Strata's pinned prefix (`strata_prefix`, see [models](models.md)), and Strata never evicts a parked prompt that holds one. Each spoken or coding-mode prompt and each set of tools offered gives a prefix of its own (the web chat marks none: each of its chats takes one slot and is evicted least recently used first), so with 4 slots the cache can fill with them: Strata then refuses every new park (its `/metrics` counts them under `conversation_cache.refused.budget`) and each switch between the voice and the chat window reads the whole prompt again (4 to 6 s), until Strata restarts. Measured 2026-12-08 on Strata Control 0.1.76 (Qwen4 q4_lite engine): with 4 slots and five distinct pinned prompts, the fifth was refused and read in full (0 of 6,165 tokens reused) where an unpinned one came back in 0.1 s. `32` leaves room for the prompts a day of use makes; the budget still caps the total. Only an engine that takes the option gets it (Strata's Qwen engines do): set `0` for one that does not, such as `strata-inkling`, which refuses to start with it. |
| `conversation_cache_min_tokens` | `2048` (`0`: park every prompt) | 0 to 262144 | Park only prompts of at least this many tokens, passed as `--conversation-cache-min-tokens`, so short side requests (a chat title, a memory check) do not take a slot from a long prompt. Jarvis's own prompts are 6,000 tokens or more, so `2048` keeps every one of them. Set `0` for an engine that does not take the option, as above. |
| `learn_experts` | `true` | `true` or `false` | For an engine whose run config starts from a routing profile (`--expert-profile`): the engine saves which experts Jarvis's requests use to `~/.local/state/jarvis/strata-expert-profile-<model>.bin` (one file per model, so one model's profile never starts another) (when it stops, and every 10 minutes between requests) and starts from that file next time, so those experts are on the card from the first request. Nothing is deleted from the model. `jarvis setup` starts the file once from a copy of the run config's own profile and never overwrites what the engine learned; `jarvis doctor` fails when it is missing or empty. A routing profile the run config names by a relative path is refused. |
| `pictures` | `true` | `true` or `false` | Read pictures with the reader the run config names: Strata's reader beside the main engine runs where `picture_reader` says, from the first picture until `vision_idle_s` without one, and makes at most 4,096 tokens of a picture (`PICTURE_TOKENS`, which Jarvis writes into the profile); Inkling's engine reads them itself. `false` drops the reader. A run config without a reader reads no pictures either way. |
| `vision_idle_s` | `120` | 10 to 86400 | Seconds without a picture before the picture reader stops. |
| `picture_reader` | `"gpu"` | `"gpu"` or `"cpu"` | Where Strata's picture reader runs. `"gpu"`: its reader on the card (`strata-vision-hip`), about three times faster (measured 2026-12-09: 1.8 s against 5.7 s for a 1,374-token screenshot), holding about 1.4 to 2 GB of VRAM while it runs; Strata reads on the processor when the card has no room, or when the engine folder has no card reader. `"cpu"`: in RAM, no VRAM. |

Jarvis sets lazy loading, one request at a time, and the log and working folder. Local mode binds to
`127.0.0.1`. Backend mode can use Strata's own VRAM reserve default on a dedicated machine. Set
`vram_reserve_mib` if other applications also need the GPU.

### Model on another machine

Use a machine you own on your network. Prepare the Strata model there with `strata launch` and stop
that launch server before Jarvis takes over. Have Jarvis on both machines, SSH access to the backend,
and the normal audio and Spotify prerequisites on the client.

1. On the backend, substitute the run-config path and the SSH name or `user@host` that works from
   the client:

   ```sh
   jarvis setup --backend --run-config /path/to/strata-model.json --ssh-target model-box --enable
   ```

2. On the client, run the command printed by setup. It forwards client loopback port `18080` to
   Strata, reads the key from the backend over SSH and runs
   `jarvis setup --remote http://127.0.0.1:18080 --enable`. If your checkout uses `uv run jarvis`, use
   it in place of `jarvis` in the printed command. You can append `--spotify-client-id` if the client
   still needs its ID.

The SSH forward is a background `ssh -fNT` process: it ends at a reboot or logout and is not started
again for you. When it is down, `jarvis doctor` says so and gives the command to start it again; run
the printed SSH forwarding command (the part before `&&`), or the same `ssh -fNT -o
ExitOnForwardFailure=yes -L 127.0.0.1:18080:<backend listen address>:<backend port> -- <ssh-target>`
by hand. To keep it up across reboots, run it from a systemd user service of your own. Choose a
different client port in both places in the printed command if `18080` is taken. Backend setup enables a user service under `default.target`, so a graphical
session is unnecessary. A systemd user manager for that account must be running.

For direct access, use `--listen IP` on the backend and an HTTPS proxy on that machine or network.
The backend itself speaks plain HTTP: with `--listen` set to anything but loopback, its key and the
conversations cross the network unencrypted. `jarvis setup --backend` and the backend's
`jarvis doctor` warn about it; keep the default `127.0.0.1` with an SSH tunnel or put the HTTPS proxy
in front.
Run `jarvis setup --remote https://your-model-host --tls-ca /path/to/ca.pem --enable` on the client
if the HTTPS endpoint uses your own CA or certificate. The file is the only trust Jarvis uses for that
endpoint, and it must name the host. A self-signed server certificate works only if it can act as a
CA (`basicConstraints=CA:TRUE`, with `keyCertSign`); otherwise make a small CA and sign the server
certificate with it, and pass the CA's certificate. Omit `--tls-ca` for an endpoint that chains to the
standard CA bundle. A WireGuard or Tailscale IP can use
`jarvis setup --remote http://PRIVATE_IP:8080 --allow-plain-http --enable` if the network tunnel
provides the encryption. Use the opt-in only on a link you trust. Public IP literals and non-loopback
HTTP host names are refused. An HTTPS host name is looked up and refused unless every address it
resolves to is loopback or private (`10/8`, `172.16/12`, `192.168/16`, `100.64/10` for Tailscale,
`fc00::/7`); `jarvis setup --remote`, `jarvis doctor` and every connection make the check.

For manual client setup, enter the backend key at the hidden terminal prompt or pipe it on stdin.
Setup accepts the raw token, a `STRATA_API_KEY=…` line, or the backend's whole key file (the line
can be anywhere in it, which is what the printed `cat` command sends). The backend key is in
`$XDG_STATE_HOME/jarvis/strata-backend.env` and the client stores its copy in
`$XDG_STATE_HOME/jarvis/strata-remote.json`, both mode 0600. The default state home is
`~/.local/state`. A new endpoint needs a fresh `--remote URL` invocation to associate its key.
Running `jarvis setup --enable` again keeps the existing endpoint and key.

`jarvis doctor` and `jarvis status` show reachability, the model and HTTP probe time. A probe is one
attempt of at most 3 seconds, and its answer, good or bad, is reused for 5 seconds, so a backend that
is down delays a request once, not at every step. When `jarvis-strata.service` still runs on a
client in remote mode, `doctor` says so and gives the command that frees its RAM and VRAM. The client reads
the model ID and any context or picture capability advertised by `GET /v1/models` when the voice
service or chat starts. Restart the voice service or reopen the chat after replacing the backend
model. If the fields are absent, set `[model].model` (default `jarvis`), `[strata].context` (default
49,152 tokens) and `[strata].remote_pictures` (default `false`) to match the backend. Jarvis sizes
its conversation against that context. Run `start`, `stop`, `restart` and `unload` on the backend
to manage the model service. Strata loads the model when a request needs it. Converting an all-local
client leaves any existing Strata unit and its enablement in place.

### What the two units set

Both units are written by `jarvis setup`; their text is `jarvis_unit` and `strata_unit` in `src/jarvis/services.py`.

| Setting | `jarvis.service` | `jarvis-strata.service` |
|---|---|---|
| `NoNewPrivileges=yes`, `LockPersonality=yes`, `RestrictSUIDSGID=yes` | yes | yes |
| `UMask=0077` (what the unit creates is private to you) | no | yes |
| `SystemCallArchitectures=native` | yes | no |
| `CPUWeight=50` (half the default, so a game wins a CPU contest) | yes | yes |
| `Slice=background.slice` (outside `app.slice`, where systemd-oomd watches memory pressure; the slice's `CPUWeight` is 30) | no | yes |
| `StartLimitIntervalSec=15min`, `StartLimitBurst=5` (in `[Unit]`) | yes | yes |
| `MemoryHigh` / `MemoryMax` | none / `4G` | `memory_max` / 10% above it |
| `LimitMEMLOCK=infinity`, `MemorySwapMax=0` | no | unless `strata.keep_in_ram` is off |
| `ExecCondition=` the memory check (`python -I -m jarvis.ramguard`) | no | yes |

- Why the model server runs in `background.slice`: loading the model page-locks tens of GiB, and the kernel reclaims
  memory while it does. In `app.slice` that reclaim counted as the apps' memory pressure, and systemd-oomd, which
  watches `app.slice` on Omarchy, killed the app reclaiming hardest beside it, such as a terminal or a game.
  `MemoryHigh`, `MemoryMax` and the memory check still limit the server.
- The voice service keeps your session's umask, so a file the file tools write at your request gets the
  mode it asks for (0644, a folder 0755). It needs no `UMask` for its own files: Jarvis writes each of them
  private on purpose (0600, folders 0700), and the model server, which writes nothing for you, has `UMask=0077`.
- A program you ask Jarvis to open (`open_app`) is started by Hyprland, not by the voice service, so
  it does not inherit these settings.
- Not set, each for a reason: `ProtectKernelModules=` and `ProtectKernelLogs=` on the voice service (in a user
  unit they put it in a private user namespace, which Spotify and every other program it starts would inherit),
  `RestrictNamespaces=` (the Azure wake word helper runs under `unshare --map-current-user --net`),
  `MemoryDenyWriteExecute=` (onnxruntime and Strata's HIP path may compile code at run time), `ProtectHome=` and
  `ProtectSystem=` (config, state and models live under home and on other disks), `PrivateNetwork=` and `IPAddressDeny=`
  (Spotify, Open-Meteo and web reads), `RestrictRealtime=` (`pw-record` and `pw-play` are not shown to
  do without real-time scheduling), `Nice=` and the `idle` scheduling policies (a reply would starve while a game
  runs; the model is paged in from disk, so `IOSchedulingClass=idle` would slow it too). `IOWeight=` does nothing: the
  user manager delegates only the `cpu`, `memory` and `pids` controllers.
- The start limit: a unit that fails five times in 15 minutes stays `failed` and shows in `jarvis status` instead
  of restarting for ever (each Strata restart reads the model again). `jarvis start` and `jarvis restart` run
  `systemctl --user reset-failed` first on a unit that is `failed`, so they bring it back.
- The voice service brings Strata back by itself (`strataguard.py`). Every minute while it is idle it
  reads the unit's state. A `failed` unit (killed by systemd-oomd, stopped by the start limit, crashed)
  is reset and started again after 1, 2, 4 and 8 minutes; after five failed tries in a row (ten minutes
  running in a row starts the count again) it is left alone and Jarvis says so once, aloud and in
  the open text front ends. Only a local Strata is kept this way. A start the memory check skipped is tried again
  every minute, as long as it takes, and the check decides whether there is room. A unit you stopped
  stays stopped, and nothing starts while a switch of modes holds the mode lock.
- Before each start the unit deletes Strata's ready file (`ExecStartPre=`). A server killed outright
  leaves that file, and `strata serve` refuses to start beside one.
- These options were checked with transient units (`systemd-run --user`). For optional checks with the model
  loaded on the GPU, see [Service units](playbook/README.md#service-units).

### Keeping the model loaded

`idle_unload_s` defaults to 86400 (24 hours), its largest value, which keeps the model loaded through the day. Measured on the
reference machine (RX 7900 XT, 64 GB RAM), a loaded idle model holds about 38 GB of RAM and 7.3 GiB of VRAM and
uses no GPU or CPU while idle. A cold load took about 107 s with a game running; Jarvis says "One moment,
waking up" while that happens. At 300 s, say, the model is freed after five idle minutes and loaded again on
the next wake word. The default `memory_max` of 44G leaves about 6 GB above the 38 GB measured, so
raise it before holding a larger model. `jarvis unload` frees the model at once.

### Keeping the model in RAM

Strata keeps most of the model in ordinary RAM that the GPU reads from (33 GiB for Qwen3.8-Flash-Next). The
kernel is free to swap that memory out when the PC runs short, and has to bring it back for the next
request. Each such move makes the graphics driver pause the GPU. Measured on the reference machine on
2026-11-25 (60 GiB of RAM, 9 GB of it available, 11 GB already in compressed swap, no game running): 2.7 GB of
the model was in swap, the server took 8.0 million major page faults in 4.5 hours, and Strata's log reported
the GPU paused during 12 of 119 model calls, by 1.5 s at the median and 9.8 s at most. A voice request's
first model call took a median 1.59 s and 5.28 s at the 90th percentile; the same call in runs one after
another took 0.57 s.

`strata.keep_in_ram` (on by default) keeps the model out of swap: the Strata unit gets `MemorySwapMax=0`
and `LimitMEMLOCK=infinity`. `jarvis restart` writes the unit from the config and, since it changed,
restarts the model server with it. How much of the pausing that removes has not been measured yet; it
takes days of use with the setting on, and Strata's log (`paused the GPU`) shows it.

What swapping the model out would win is small. Its weights are quantized and barely compress: a 256 MiB
slice of Qwen3.8-Flash-Next's file takes 251 MiB under zstd, so on compressed swap in RAM (zram, the
default on many desktop distributions) moving it out frees about 2 % of what it moves. Only swap on a disk
makes real room, and then the cost is the pause plus a disk read. With the setting on, the rest of the PC
swaps a little sooner instead, and `jarvis unload` still frees all of the model's memory before a heavy
game. With no swap the unit's memory limits matter more: past `strata.memory_max` the kernel slows the
server down rather than swapping it, and past `MemoryMax`, 10% higher, it stops the server, so keep that
limit above the model's own size, as the default is.
Turn the setting off when the PC swaps to a disk and a game needs the room more than Jarvis needs a quick
answer.

`MemorySwapMax=0` works in any user unit. The lock does not by default: a user unit can raise a limit only
up to its user manager's hard limit, and for locked memory that is 8 MiB on a stock systemd (the unit still
starts, with that limit). To raise the hard limit for your own user services and leave the default as it
is, as root:

```ini
# /etc/systemd/system/user@<your uid>.service.d/memlock.conf
[Service]
LimitMEMLOCK=8M:infinity
```

then `systemctl daemon-reload`, and log out and in. The swap setting alone already keeps the model from
being swapped; the lock is what Strata's own start-up text asks a systemd service for.

### Refusing a load that does not fit

Strata reads the model's experts into RAM when it loads. Jarvis checks first, because a load that did not
fit made the kernel fail page allocations and ended a running game. The need is the
size of the model file the profile serves (`--native`; a second file the run config names, such as
`--ple-gguf`, is not counted); what is available is `MemAvailable`, plus, for a restart, the anonymous memory the
running server holds (read from its cgroup), which the restart frees before the load. A load that would leave
less than `strata.min_free_ram_mib` is refused, with the figures, and nothing is started:

| Where the model loads | What happens when it does not fit |
|---|---|
| `jarvis start`, and `jarvis restart` when the server is stopped or its settings changed | Says why on stderr, changes nothing, exits 1. The same on a backend. After a start that systemd reports as made, a server that is not running is a failure too ("the model server did not start", with the memory reason when there is one). |
| The model server's unit, however it is started (`systemctl --user start`, the voice service pulling it in, a crash restart) | `ExecCondition=` runs `python -I -m jarvis.ramguard`, which reads the config and the profile when it starts and exits 75 with the reason in the journal. The start is skipped (`Skipped due to 'exec-condition'`): the unit stays `inactive`, is not `failed` and is not retried, and `systemctl start` still exits 0. `jarvis start` and `jarvis restart` look again afterwards and refuse with the reason. Run `jarvis start` when there is room. The check fails open: the unit runs it through `/bin/sh` so that only its own exit 75 skips the start, and a check that crashes, cannot read the config or is not there lets the server start. |
| A switch of modes that restarts the server (`jarvis model`, the chat's `/model`, the model's own switch) | The server is left as it is, Jarvis stays in its mode and says why. |
| `jarvis update` restarting the server for new settings | The server is not restarted and keeps what it loaded; the rest of the update goes ahead and the reason is printed. `jarvis restart` reloads when there is room. A rollback restores the old unit, which has no check, and restarts it: that only reads back a model the server held before. |
| `jarvis update --apply` installing a newer Strata, which test-starts the model | Checked before the services stop and again once they are down. The update waits for the next apply, says why on stderr and is audited; `jarvis doctor` notes the wait. |
| `jarvis run` loading the model at start, the wake word loading it after `jarvis unload`, a resume | Logged, and nothing asks the server to load. The next wake word asks again. A server that already holds the model, or a load already under way, is never refused: its memory is no longer in `MemAvailable`. |
| A request that finds the model unloaded, or the server down because its unit refused to start | Jarvis answers that it cannot load its model for lack of memory, and to run `jarvis start` if the server is stopped, instead of letting the server load it. |

Every refusal is audited as `ram_refused`: where it came from, the need, the memory available (with the credit
a stopping server gives back), the margin and the model file.

`jarvis doctor` shows the check as a line (`memory for the model`) with the figures; it fails while a load
would be refused, and in the check `jarvis update` runs afterwards it is only a note, so an update is not
undone because a game is running. When the memory is short, close the game or whatever else is large and
start again, or set `strata.allow_low_ram = true` to load anyway. A file size or `/proc/meminfo` that cannot
be read never blocks a load.

The check is a size comparison, not a measurement of the load: a model whose engine uses much more than its
file (a long context, `strata.kv_resident`, the picture reader, the prompts parked under
`strata.conversation_cache_mib`) needs a larger `min_free_ram_mib`.

With `strata.resident_experts` the need is not the file: Strata keeps in RAM only the experts that fit with
`min_free_ram_mib` left free and reads the others from the file, so the check refuses a load only when
`MemAvailable` (with the credit) is below the margin itself. `jarvis doctor` says "keeps in RAM only what
fits" in place of the need.

### The speed projection

Strata ships a control vector for Qwen3.8-Flash-Next, its "experimental speed projection" (in its
control component's `data/experimental-speed-projection/`, with a README). Strata's own README says what it
does: the engine removes one direction from the model's activations, and the model then declines far fewer
requests (1 of 50 against 50 of 50 on its authors' test). That takes away a safety behaviour of the model.
It also shifts the model's answers slightly on ordinary text, and costs 0.2 to 0.4% per token. Strata's
setup leaves it off.

To load it, add its options to the model's run config, either in `args` or in `user_args`, which Strata keeps
when its setup runs again. Take the values from the JSON file beside the vector:

```json
"user_args": ["--control-vector", "/path/to/Qwen3.8-Flash-Next-experimental-speed-projection.gguf",
              "--control-vector-layer-range", "4", "44", "--cvec-mode", "project", "--cvec-dir", "per-layer"]
```

Then run `jarvis restart`. With `strata.speed_projection` on (the default), Jarvis keeps whatever vector the run
config loads; off, it leaves the vector out without touching the run config. Jarvis's own boundaries do not
depend on the model declining anything: every action still passes the policy and the
audit log in code.

Measured on 2026-11-30 with the router benchmark ([models.md](models.md#size-of-the-model-file)): a narrower vector over
layers 8 to 33 called the right tool as often as the bundled one and declined no more requests. It comes from
Strata pull request [#2965](https://github.com/Niko1221/Strata/pull/2965), closed without merging. Its README gives
a KL from the stock model of 0.026, against 0.043 for the bundled vector. To use it, load
it the same way with `--control-vector-layer-range 8 33`.

Strata ships no vector for Qwen4-35B-A3B. The one on the reference machine was made locally (layers 13 to 25).
How such a vector is made and judged, and the results of the last search, are in
[the projection playbook](playbook/projection-vector.md).

## `[coding]`: coding mode

Jarvis is in one of two modes, `normal` or `coding` ([ADR 0017](adr/0017-coding-mode.md)). Coding mode is for
programming work: more model calls, longer replies, more thinking, a larger context, a part on programming
added to the prompt, and, when you set one, a model of its own.

- **Switching.** `jarvis model` shows the mode, whether the model is loaded, and each mode's model by its
  short name with what the mode is for; the chat's `/model` menu lists each mode's model and purpose too. `jarvis model
  coding` and `jarvis model normal` switch, and so does `/model` in the chat. Where `auto` is on, the model
  switches by itself when a request is programming work, and back when you say that work is over
  (`switch_model`; switch it off like any tool with `jarvis tools switch_model off`). After
  `back_after_s` without a request in coding mode Jarvis goes back to normal. If coding mode has
  already expired at startup, the voice service tries to switch back to normal before warming
  the model. In the chat, `/config` has
  these under Mode: `back_after_s`, `coding.chat.auto` and `coding.voice.auto`. What the chat changed since
  it started (`/effort`, `/format`, `/config`) is kept when the mode changes; coding mode still starts at
  its own `[coding.chat]` values where it sets them.
- **The model.** `strata.coding_run_config` names Strata's run config for the coding model, as
  `strata.run_config` does for the usual one: run `strata launch` for it once, then `jarvis setup
  --coding-run-config <its strata-<model>.json>`. Unset, coding mode keeps the usual model. With two
  models, a switch restarts the model server: the first model is out of memory before the second loads, so
  only one is ever in memory, and Jarvis says before it starts how long the load took the last time. A
  switch is refused while Jarvis is answering a request anywhere (the voice service, a chat window or
  `jarvis ask`), and a request that begins during a switch waits for the model server to come back. `jarvis doctor` checks the coding
  model's files too.
- **Every switch is audited** (`mode_switched`: from, to, by the owner, the model or the idle time, the
  model's name, whether the server restarted, the seconds).

With a remote backend, the same mode commands and tool change the local prompt, request limits,
temperature and tool settings. Both modes use the backend's current model and context. Configure
the served model on the backend.

| Key | Default | What it does |
|---|---|---|
| `back_after_s` | `1800.0` | Back to normal after this long without a request in coding mode; `0` never |
| `context` | `49152` | The model server's context in coding mode (`strata.context` in normal mode) |
| `temperature` | `"model"` | The sampling temperature in coding mode. `"model"` sends none, so Strata samples as the model's card says, except on a run config that drafts with MTP (`--mtp`) and has no `sampling` block: Strata before 0.2.22 keeps such a request greedy, and `jarvis doctor` warns. A number sets one, and Strata adds the card's other values (Qwen3.8-Flash-Next while it thinks: top_p 0.95, top_k 20, with the card's temperature 1.0). Greedy and low temperatures make long agent runs loop |
| `request_timeout_s` | `600.0` | How long one model call may take in coding mode (`model.request_timeout_s` in normal mode). One call can write a whole file or think at length, which takes minutes at the coding model's speed |
| `vram_reserve_mib`, `memory_max` | `4096`, `"44G"` | The same keys of `[strata]`, for coding mode only; unset (`0`, `""`): `[strata]`'s |
| `expert_vram_gib` | unset | The same key of `[strata]`, for coding mode only; unset (absent): `[strata]`'s |
| `kv_resident`, `keep_in_ram`, `pictures`, `effort_position` | unset | The same keys of `[strata]`, for coding mode only; unset (absent): `[strata]`'s. Here `0` and `""` count as set: `kv_resident = 0` leaves the run config's own, whatever `[strata]` sets. A switch that changes one restarts the model server. Pinned RAM from a larger `kv_resident` counts against `memory_max`, so raise that too |
| `reasoning_budget_tokens` | `4096` | Strata's cap on thinking in coding mode |
| `tools_off` | `[]` | Tools not offered in coding mode |
| `write_roots` | `[]` | Folders Jarvis may also write in coding mode, besides `files.write_roots` |
| `prompt` | `""` | Your own instructions for programming work, added to the prompt in coding mode |

### `[coding.shell]`: commands in a project folder

In coding mode, in the chat and in T3 Code (`jarvis acp`), Jarvis has `run_command`: one shell
command in a project folder, as a developer runs at a terminal (`git`, `bun`, tests, linters, a
build). It runs without a question ([`[boundaries]`](#boundaries-what-jarvis-may-do)). A command is
serious when text from off this PC is in the request or the conversation it remembers: a web or Reddit page,
a message, a picture, a song's details, PC audio, an earlier session read back, or a summary of any outside text. Text
from the PC itself does not count: your files, a command's output, a process listing, a skill. A serious command is refused when PC audio had just
played over the request ([`[boundaries]`](#boundaries-what-jarvis-may-do)). It needs `bwrap` (the `bubblewrap`
package) and a kernel with Landlock's network rules (Linux 6.12 or newer), and runs only for your own request, never one heard in PC audio or a scheduled one.

The folder must be one Jarvis may write (`files.write_roots`, `coding.write_roots` or the
workspace), never a write root itself. The command runs as you in a sandbox, inside a user scope
with the limits below: `/usr` and `/etc` read-only; the `tool_paths` read-only and first on `PATH`;
an empty home and `/tmp` of its own; the project folder the only place it can write; nothing else
of your home; the network on, but TCP connects only to ports 53, 80 and 443, so it cannot open a
TCP connection to this PC's own services on loopback (T3 Code, a browser's debugging port, the
model server) or to other ports on your network (UDP is not fenced); an environment of its own with `CI=1`, so tools run headless and ask
nothing; commits made in the persona's name. When it ends or runs out of time, everything it
started is killed. With `background` a command keeps running instead, for a dev server you try while Jarvis
works: it gets a free port in `$PORT` (and `127.0.0.1` in `$HOST`), and Jarvis gives you its link. It must listen
on this PC only: a watcher checks its listening sockets every 2 seconds and ends it at once if one listens on any
other address. Jarvis records each one by its systemd scope and process id, and ends exactly that scope when it is
stopped (`stop_command`), when it runs past `background_max_s`, when the conversation is cleared or forgotten,
when Jarvis leaves coding mode, and with the chat window.

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `enabled` | `true` | `true`, `false` | Offer `run_command` in coding mode. |
| `timeout_s` | `180` | 5 to 600 | Seconds one command may run. |
| `memory_max_mib` | `4096` | 256 to 65536 | Memory one command may use, with no swap. |
| `cpu_percent` | `400` | 10 to 6400 | CPU one command may use, in percent of one core. |
| `tasks_max` | `1024` | 16 to 8192 | Processes and threads one command may have. |
| `background_max_s` | `14400` | 60 to 86400 | Seconds a command kept running in the background (a dev server) may run before it is ended. |
| `max_background` | `3` | 0 to 10 | Commands that may run in the background at once; `0` offers no background commands and no `stop_command`. |
| `tool_paths` | `~/.bun/bin` and mise's bun and node installs | up to 16 folders | Tool folders bound read-only and put on `PATH`; one that does not exist is left out. |

**Coding mode with the whole PC.** Coding mode is meant for when nothing else needs the PC: no game, no other
heavy program. It then does best with most of the graphics card and memory. The model's experts that fit on the
card are read many times faster than those computed from RAM, and room for the conversation cache saves reading
a long prompt again. Keep `[strata]`'s game-friendly values for the normal mode and give coding mode its own:

```toml
[coding]
vram_reserve_mib = 1536   # leave the desktop 1.5 GB of VRAM (Strata sizes its expert cache from the rest)
kv_resident = 65536       # the whole coding context on the card (match `context`)
memory_max = "48G"        # MemoryHigh of the model server; MemoryMax is 10% above it
```

Size `memory_max` to the PC: leave the desktop and Jarvis itself at least 6 GB above `MemoryMax` (past
`MemoryMax` the kernel stops the model server). The RAM guard still refuses to load a model the free memory
would not hold (`strata.min_free_ram_mib`, [ADR 0029](adr/0029-refuse-a-load-that-does-not-fit.md)). With these, a game started
while coding mode is loaded finds little VRAM free: go back to the normal mode first (`jarvis model normal`, or
let `back_after_s` do it).

`[coding.chat]` is laid over `[chat]` and `[coding.voice]` over `[agent]` while Jarvis is in coding mode. Each
holds only what coding changes. A key you take out of the file takes coding mode's own value in the table
below, not the channel's; only a key the table lists as unset (`thinking_max`, and `memory_tokens` and `tool_text_chars` in
`[coding.voice]`) keeps the channel's own. To have the channel's value, write it. Everything else
(`chat.resume`, `chat.verbosity`, the voice's `memory_idle_s` and so on) is never touched.

| Key | `[coding.chat]` | `[coding.voice]` |
|---|---|---|
| `max_steps` | `20000` | `20` |
| `max_tool_calls` | `40000` | `40` |
| `max_seconds` | `14400.0` (up to 86400) | `300.0` |
| `no_progress_calls` | unset | unset |
| `reply_tokens` | `8192` | `4096` |
| `tool_text_chars` | `20000` | unset |
| `memory_tokens` | `40000` | unset |
| `thinking` | `medium` | `low` |
| `thinking_tokens` | `2048` | `512` |
| `thinking_max` | unset | unset |
| `thinking_raised_tokens` | `8192` | `2048` |
| `auto` | `true` | `false` |

The chat's overlay is for long, written work: time is its ceiling (four hours by default), the step and call
counts are set so high that no run meets them, and the no-progress guard (`no_progress_calls`) ends a run
that goes nowhere. When a long run's messages outgrow the model's window, old call arguments and results are
cut first, then the work so far is summarised by the model and the run goes on by itself from the summary,
with your words, the todo list and what it read still marked as they were. Desktop chat, ACP and the web
chat share this; the web chat's profiles all get the same budget. The voice's is small on purpose: a spoken, `jarvis ask` or
scheduled request stays a quick command with its short memory, and only gets room to write a file.
`coding.chat.auto` also governs the web chat, where each chat keeps its own mode and, since no model loads
there, the model also leaves coding mode once the conversation has moved off programming (ADR 0051). `auto` is
off for the voice because a model load in the middle of a spoken request is a long silence, and every spoken request
after it would be answered by the coding model; set `coding.voice.auto = true` to let spoken requests switch
too. `memory_tokens` is still held to what the context leaves, as in `[chat]`.

## `[spotify]`: your own Spotify developer app

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `client_id` | empty | text | Your app's client ID. There is no client secret. `--spotify-client-id`. |
| `redirect_port` | `8765` | 1024 to 65535 | Port of the login callback, `http://127.0.0.1:<port>/callback`; your app must list exactly this redirect URI. |
| `device_name` | empty | text | Preferred player, matched by name ignoring case. Empty means whichever player is active or listed. |
| `close_match` | `0.8` | above 0, up to 1 | How similar a search result must be to your words to be taken as the answer. Names are compared by spelling and by sound, whichever is closer. |
| `loose_match` | `0.6` | above 0, up to 1, and not above `close_match` | The weaker similarity used to accept an artist or a library item, and the least a hit must have to be played at all once a wider search found nothing close. |
| `queue_max` | `20` | 1 to 100 | Most songs one queue request may add. |
| `search_pages` | `8` | 1 to 20 | Search result pages read while looking for a match. |
| `library_refresh_s` | `21600` | 60 or more | How often the playlist and liked-songs cache is refreshed in the background. |
| `playlist_changes` | `false` | `true`, `false` | Whether Jarvis may add the song playing to one of your playlists. Off: no tool offers it, a request to change a playlist is refused in code, and the login does not ask for the playlist-changing permissions. Playing and listing playlists work either way. On, only the owner's own request changes a playlist (from the microphone or a text front end), unless `playlist_changes_by_others` is on too. |
| `playlist_changes_by_others` | `false` | `true`, `false` | With `playlist_changes` on, let a request that is not the owner's own change a playlist too: a scheduled one, one begun by the note that a question went unanswered, a microphone request PC audio played over, and one heard in PC audio while the PC-audio grant is on (without the grant, a request heard in PC audio changes nothing at all). Off, such a request is refused in code before Spotify is asked anything. It is its own switch: `jarvis pc-audio --authority` neither turns it on nor follows it, and it gives PC audio nothing the grant does not. While it is on, each start of the voice service records it in the audit log (`service_started`, `playlist_changes_by_others`). |

The login (`jarvis spotify-login`) asks Spotify for: reading and controlling playback, reading what plays and
what played recently, reading and changing your library (Liked Songs), reading your playlists, and reading your
top items and the artists you follow. With `playlist_changes` on it also asks for changing your playlists
(`playlist-modify-private`, `playlist-modify-public`). A login made while it was off lacks those: everything
else works, `jarvis doctor` notes what is missing, and adding to a playlist tells Jarvis that Spotify needs you
to log in again. Run `jarvis spotify-login` once after turning it on. A login that already holds them keeps
them when you turn it off; Jarvis just never uses them. To drop them, remove Jarvis's access in your Spotify
account's app settings, then run `jarvis spotify-login` again.

## `[audio]`: microphone, wake word, speech and voice

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `source` | empty | PipeWire source node name | Microphone: a node name or serial. Empty means the default source. `jarvis doctor` checks that it names a microphone (an `Audio/Source` node) that PipeWire lists. A capture that sends no audio for 5 s counts as lost and is reopened. `--mic`. |
| `wake_words` | `["hey_jarvis", "yo_jarvis"]` | 1 to 8 distinct names, each up to 40 characters: lowercase letters, digits and `_`, starting with a letter or digit | The LiveKit wake word models that listen, side by side: each is `<data_dir>/wake/<name>.onnx`, and any of them wakes Jarvis. A model that is missing or cannot be loaded is left out with a warning in the log and the rest still listen; `jarvis doctor` fails when none of them has a file or when a file does not load (it names the file and the error), and notes each one that is missing. A model uses its score in `wake_thresholds`, else `wake_threshold`. `jarvis wake --words hey_jarvis,yo_jarvis` sets the list; `jarvis wake` lists every model in that folder as on or off, and marks one that is on but has no file. Only `hey_jarvis` is downloaded; train others as [Models](models.md#wake-word-and-end-of-speech) says. |
| `wake_threshold` | `0.5` | above 0, below 1 | LiveKit's wake word score needed. Higher means fewer false wakes and more misses. The service log shows each wake's score. |
| `wake_thresholds` | empty | up to 32 wake word names, each with a score above 0, below 1 | A wake word's own score needed, in place of `wake_threshold`, as a table: `[audio.wake_thresholds]` then `jarvis = 0.85`. Each model scores on its own scale, so one that wakes too often at the shared score can be given a higher one; [Models](models.md#wake-word-and-end-of-speech) has the measured figures. A name that is not in `wake_words` is kept but does nothing; `jarvis doctor` notes it, so a misspelling shows. `jarvis wake` shows each own score beside the model's name and in its first line. When several models pass in one frame, the log names each with its score and threshold. |
| `keep_wake_clips` | `false` | true or false | Keep the audio of each wake at the microphone, to retrain the wake word with your own false wakes. Off by default, since it records the microphone. A clip is up to 3 s of what the wake word model scored, and about a second after the wake, as a 16-bit mono WAV, with a JSON file beside it: the model's name, its score, the score it needed, the time (UTC) and how the wake ended: `no_request` (nothing was made out after it), `cut_off` (the request or its reply was interrupted, dropped or failed) or `answered`. The newest 200 stay in `~/.local/state/jarvis/wake-clips/`, for `privacy.keep_days` at most. While Jarvis listens idle it also follows each wake word's score: a try that peaks between 0.15 and the threshold is a near miss, and the up to three highest from 1 to 15 s before a wake are saved beside its clip as `near-*` files (about 2 s of audio around the peak, a JSON file with `kind` `near_miss`, the model, the peak score, the threshold and the seconds before the wake), the newest 200 of them apart from the wakes. Each near miss is also logged at debug level (`wake near miss: <model> <score>`) and counted in the audit log (`wake_near_miss`: model, score and the number left out, at most one every 5 s), numbers only. `tools/wake_clips_export.py` lists the clips and copies them for a retrain ([wake training](playbook/wake-training.md#retrain-on-your-own-clips)). Speaker sound the microphone picks up around a wake is saved with it, with `listen_to_pc` on too. Not kept: a wake PC audio heard too or whose request your speakers played (its near misses with it), a near miss with no wake after it, one said while you dictate or whose request dictation takes, one not yet 2 s past its end when Jarvis stops, one ignored while Jarvis is idle at the lock screen, and one the Azure model heard. See [Privacy](privacy.md). `jarvis restart` applies a change. |
| `keep_request_audio` | `false` | true or false | Keep every activation said to Jarvis, at the microphone and in PC audio, as a library to train the wake word and check speech to text on ([ADR 0044](adr/0044-voice-library.md)). Off by default, since it records the microphone and other people's voices in PC audio. Only an activation keyword records; a follow-up without one is not recorded. Each activation is two 16 kHz mono WAV files sharing one id in `~/.local/state/jarvis/voice-library/YYYY-MM-DD/` (the UTC day): `<id>.wake.wav`, about 5 s before the keyword, the keyword and about a second after it, and `<id>.request.wav`, from the end of the keyword to the end of what was said; with `<id>.json` beside them and a line in that day's `index.jsonl`: `source` (`mic` or `pc`), `app` (the PC-audio app when only one is listened to), `origin` (`owner_speech` or `pc_audio`), the wake word, its score and the score it needed, the lengths (`lead_s`, `wake_s`, `request_s`), `time` (UTC), the transcript `session`, `outcome` (`answered`, `cut_off`, `no_request` or `duplicate`), `text` (the transcript, the label) and `heard_in_pc_audio`. The 5 s before the keyword are the frames already read, held by reference, so idle listening does no more work. Written on a thread of its own, 2 s after the activation, never slowing it. Folders 0700, files 0600. `privacy.keep_days` does not expire it; `request_audio_max_gb` caps it, and `jarvis forget --everything` and `/forget all` delete it. `tools/voice_library.py` exports training sets from it, pairing the files by id ([wake training](playbook/wake-training.md#train-on-the-voice-library)). See [Privacy](privacy.md). `jarvis restart` applies a change. |
| `request_audio_max_gb` | `5` | over 0, up to 10000 | The most the voice library (`keep_request_audio`) holds, in GiB; past it the oldest recordings are deleted first. About 31 KiB a second of audio, so 5 GiB holds about 46 hours of requests. `jarvis restart` applies a change. |
| `wake_engine` | `livekit` | `livekit` or `azure` | Which wake word model listens. `azure` uses your Azure custom keyword model; see [Azure wake word](#azure-wake-word). `jarvis wake livekit\|azure`. |
| `azure_keyword_model` | empty | path to a `.table` file | The Azure custom keyword model. `jarvis wake azure --model FILE`. |
| `azure_python` | empty | path to a Python | The Python that has the Speech SDK. Empty means `<data_dir>/azure-wake/venv/bin/python`. |
| `vad_threshold` | `0.5` | above 0, below 1 | Speech probability that starts speech. |
| `vad_neg_threshold` | `0.0` | 0 to below 1, and not above `vad_threshold` | Once speech has started it goes on while the probability stays above this, so a breath or a soft syllable inside a sentence is not taken for the end. `0` means `vad_threshold` less 0.15 (never below 0.01), as Silero's own segmenter does, 0.35 at the default. Set it equal to `vad_threshold` for no margin. It applies to the end of every request, answer and follow-up. |
| `no_speech_timeout_s` | `4.0` | above 0, up to 30 | How long Jarvis waits for a request after the wake word. In PC audio, speech heard immediately after the built-in detector fires can still be the wake phrase, so silence only ends that capture once this window has elapsed. |
| `end_silence_s` | `1.0` | above 0, up to 5 | Trailing silence (below the exit threshold) that ends a request. A shorter wait answers sooner but can end a request at a pause to think. A request after the wake word, by mic or PC audio, needs at least 0.15 s of speech (two 80 ms frames) or it is dropped without a word: a click is not a request. With the Azure wake word, the keyword's last quarter second, handed over with the request, neither starts the request nor counts toward that 0.15 s. After the keyword Jarvis waits up to `no_speech_timeout_s` for speech, as with the built-in wake word. |
| `max_utterance_s` | `20.0` | above 1, up to 120 | Longest request. |
| `barge_in` | `true` | true or false | Listen for the wake word while Jarvis works or speaks. Your voice can start a new request. Over a reply or while Jarvis works, the wake word pauses it while Jarvis listens. With no request within 2 s, the reply goes on from the sentence it cut, and the work goes on. A named PC app can interrupt a PC-audio reply or an announcement once Jarvis captures its request. A request from a named app waits its turn while a reply to you plays. The all-output monitor waits until Jarvis is idle. See [ADR 0003](adr/0003-pc-audio-is-not-the-owner.md) and [ADR 0008](adr/0008-speak-while-writing-and-barge-in.md). |
| `barge_in_mode` | `"wake"` | `"wake"`, `"speech"` | What holds Jarvis while it speaks. `"wake"`: the wake word. `"speech"`: also half a second of unbroken speech, with no wake word; what you said is the start of the request (a wake word in it stays in the words), the model decides what it means, and with no more speech after that half second, at least 0.15 s of it, the reply goes on, so a single short word such as "stop" needs the wake word. Not while another program plays audio, whose voices reach the microphone too. Needs `barge_in`. For headphones: on speakers Jarvis would hear its own voice, since nothing cancels its echo. |
| `barge_in_threshold` | `0.5` | above 0, below 1 | While Jarvis speaks, a LiveKit wake word needs at most this score (a lower threshold of its own still holds). Jarvis's voice in the microphone lowers your score: with its voice as loud as yours, recall at 0.76 fell from 99 % to 71 %, and at 0.5 it was 94.5 % ([models.md](models.md#speaking-over-jarvis)). Each of its sentences is checked against this score before it plays, so it cannot stop itself. When the wake word is missed over its speech, the log says the closest score heard. The Azure keyword model has no score and is not affected. |
| `listen_when_locked` | `true` | true or false | `false`: while the Omarchy lock screen is up, Jarvis takes no request: not after the wake word, not in the follow-up window, not spoken over a reply (the wake word still stops its speech), and none from PC audio. It asks the shell (`omarchy-shell lock isLocked`) once such a request is heard, and a state it cannot read counts as locked; `jarvis doctor` checks it can be read. `true` lets anyone at a locked PC talk to Jarvis. |
| `follow_up_s` | `6.0` | 0 to 15 | Seconds after a spoken reply in which the next request needs no wake word; 0 turns it off. The window opens once the reply has finished playing, only after a request in your own voice, and never while Voxtype dictation is recording or transcribing or a Voxtype meeting runs, or while that cannot be read (`voxtype status`, see [Dictation and meetings](#dictation-and-meetings)); with `listen_to_pc` on, speech heard while PC audio also held speech is dropped; speech shorter than 0.3 s (a cough, a click) is ignored and the window listens on; speech in it that cannot be made out is dropped without a word. No window opens while another program plays audio (music, a video, a game, a call), or while PipeWire cannot be read (`pw-dump`), and speech heard in the window is dropped if such audio started meanwhile (see `follow_up_over_audio`). The wake word inside the window starts a request as usual. Background speech in a quiet room can still start a request: if it does, shorten the window or set 0. |
| `wake_greeting_s` | `1.5` | 0 to 30 | Seconds of silence after the wake word, said at the microphone, before Jarvis greets you aloud ("Yes?", "Go ahead.") and goes on listening for the request without another wake word. The chime always plays at once; a spoken wake line (`acknowledge = "spoken"`) takes the greeting's place. Words you start just as the greeting begins are lost with its echo, so say them again. No greeting follows a wake word that PC audio said at the same moment. 0, or a value not below `no_speech_timeout_s`, keeps only the chime. |
| `follow_up_over_audio` | `false` | true or false | `true` opens the follow-up window even while another program plays audio. Sung lyrics, a video or a game's voices are then taken as your next request as readily as your own voice. |
| `working_line_s` | `3.0` | 0 to 60 | Seconds into a request, with nothing said yet, after which Jarvis says what it is doing: what it is doing by purpose ("Searching the web for kettle descaling.", then "Researching kettle descaling." while it reads what it found, named by the request's first search), or "Still thinking.", or "Working on it.". While still nothing is said it speaks again 20 and then 40 seconds later ("Still researching …" or "Still working on it." when the work has not changed), three lines at most. An operation that takes seconds (a web search or read, a screenshot, the browser) is named as it starts, without waiting for the timer. It says nothing when words are already on their way, after the line about the model waking up, while paused or after a hush, for a scheduled request, or for one heard in PC audio. During research the model may say its own line as a web or Reddit look-up starts, in its own words and the style you set ([ADR 0045](adr/0045-model-narrates-its-research.md)): it takes a fixed line's place, so the next fixed line waits the gap after it, and that look-up is not named too. 0 turns all of these lines off, the model's own too. |
| `acknowledge` | `"spoken"` | `"spoken"`, `"sounds"`, `"off"` | How Jarvis shows it heard you. `"spoken"`: the wake word said at the microphone is answered at once with a short line that names you from `owner.name` ("Yes, Sam?", "Go ahead, Sam.", never the same line twice running; "Yes?" with no name set) in place of the wake chime, and a request it took gets a short line ("Sure, on it.", "Okay, one moment.") half a second into the work, in place of the heard cue, unless the model has begun writing the answer by then, a progress line has played, or something is playing, so a quick answer is never held back; an answer that comes while the line plays is made meanwhile and follows it at once. The lines are made ahead in the voice in use when the service starts, and again after the voice, the language it speaks or your name changed, the wake lines that name nobody first (ready a fraction of a second after a start, and used until the rest are made); until they are ready, and if they cannot be made, the sounds play. What the microphone hears while the wake line plays, and a quarter second after, is cut from your request, and Jarvis waits that much longer for it: say the request once the line ends (words said in the same breath as the wake word are lost), or use `"sounds"`. No greeting (`wake_greeting_s`) follows a wake line. A wake word heard in PC audio, or said by PC audio at the same moment, gets a line with no name (whoever spoke is not known), and a request heard in PC audio no line; a scheduled request gets neither, and the wake word said over Jarvis's own speech keeps the chime. The low note and the failed cue play as with `"sounds"`. `"sounds"`: the wake chime, then a soft falling chime as soon as a request said at the microphone or heard in PC audio is taken, before it is made out and answered, so a pause before the reply does not sound like Jarvis missed it, one low note when the wake word ends with no request (nothing said, or too short to be one), and a low falling pair (the failed cue) when a request you spoke fails: the model or agent errors, or your words cannot be made out, played just before Jarvis says so. The failed cue is never played for a request heard in PC audio or one that runs on its own. `"off"`: only the wake chime. Replaces `heard_cue` (schema 4): `heard_cue = false` became `"off"`. |
| `thinking_sound` | `false` | true or false | A soft, short sound that repeats every few seconds (the first after 1 s) while Jarvis works on a request you said and has said nothing yet. It stops the moment Jarvis speaks, says a working line or you ask for quiet, and never plays for a request heard in PC audio, one that runs on its own, or while every PC output is listened to (`pc_audio_apps = []`). It runs only while a request does, so an idle Jarvis uses nothing for it. Its level follows `cue_level`. Off by default; a new key, so an older config file needs no migration. |
| `cue_level` | `5` | 1 to 10 | How loud the chimes and the thinking sound play: 5 as made, 10 twice as loud, 1 a fifth. |
| `voice` | `kokoro:af_heart` | text | `kokoro:<name>` for Kokoro, `rvc:<name>` for a configured RVC voice, or a Piper voice name. `jarvis voice` lists your RVC voices and the 28 English Kokoro voices, and `jarvis voice af_heart` switches the running speaker (`female` and `male` pick `af_heart` and `am_michael`). Each Kokoro voice is brought to the same speech level by a fixed gain, so switching does not change the loudness; the other voices in Kokoro's file are for other languages and sound wrong. A blend of two to four listed voices is a voice of its own, `kokoro:bf_emma*0.6+af_nicole*0.4` (a weight left out is 1; weights are shares): it speaks with the weighted mean of their styles, at their weighted level, with the accent of the heaviest, and sings with it too. `jarvis voice 'bf_emma*3+af_nicole'` selects one. See [models.md](models.md). |
| `speech_speed` | `1.0` | 0.5 to 3.0 | Speaking speed, for Kokoro and Piper voices: 2.0 says the same words in half the time. `jarvis speed` shows it, and `jarvis speed 1.5` applies it to the running speaker. Past about 2.0 words start to blur. |
| `kokoro_phoneme_map` | `false` | true or false | Kokoro voices only. Rewrite espeak's phonemes into the symbols Kokoro was trained on (`eɪ` to `A`, `aɪ` to `I`, `tʃ` to `ʧ`, `r` to `ɹ`, and the rest of the table in `src/jarvis/phonemes.py`) before they are spoken. Off, Kokoro gets espeak's raw output, as the kokoro-onnx package does. It is off until you have heard it help: set it, run `jarvis restart` and compare a few sentences. |
| `speech_server` | `""` | `http://address:port` | A whisper.cpp server on another machine of yours ([speech-server.md](speech-server.md)), asked before Voxtype for everything Jarvis transcribes. Empty: Voxtype on this PC only. It must be an address, not a name: one of Tailscale's (`100.64.0.0/10`), reached through Tailscale only, or this PC's own. When it does not answer, Voxtype transcribes here and the server is left alone for 30 s. The `transcribe_*` keys below are Voxtype's; the languages and the vocabulary hint apply to both. Takes a restart. |
| `speech_server_model` | `""` | text, up to 100 characters | What the speech server runs, such as `large-v3 q5_0`. The web chat's diagnostics show it as the speech-to-text model, with this PC's own beneath it as the fallback (`Fallback: large-v3-turbo (whisper)`). Empty: they say `Speech server`. A name only; the server reports none, and nothing else reads it. |
| `clean_speech` | `true` | true or false | Turn the noise behind your speech down before it is transcribed, on the speech server or here, with half of the original mixed back in ([what it gains](models.md#turning-noise-down-first)). Works only once its model is in `data_dir`: `uv run tools/get_speech_tools.py --only clean`. It adds about 0.1 s per second of speech and 0.4 GB of memory. In the web chat the words that stay are cleaned; those shown while you still speak, and the sound of videos, are not. The web chat's service loads the model at its first recording. Takes a restart. |
| `transcribe_engine` | `whisper` | text | Voxtype `--engine`. Empty means Voxtype's own. Jarvis supports `whisper`, `parakeet`, `cohere` and `gguf` (Qwen3-ASR and other checkpoints Voxtype runs natively). |
| `transcribe_model` | `large-v3-turbo` | text | Voxtype `--model`: a model name or a full path to a model file. Empty means Voxtype's own. For `parakeet`, `cohere` and `gguf`, a full path to a `.gguf` file goes in Jarvis's own Voxtype config instead, in the section Voxtype reads it from; the `gguf` engine is also told the architecture the file names. The vocabulary hint goes only to Whisper, the one engine that reads it. The model must already be downloaded; `jarvis doctor` checks Whisper models and model files. Voxtype's CPU build runs every engine on the CPU; its GPU build is chosen system-wide (`voxtype setup gpu`). With Voxtype's GPU build, a spoken request whose Whisper model does not fit in the graphics card's free memory is transcribed on the CPU, which beats waiting for the local model or a game to be moved off the card. |
| `transcribe_threads` | `8` | 1 to 256 | CPU threads for speech-to-text, written to Jarvis's own Voxtype settings file for Whisper and for the GGUF engine (`transcribe_engine = "gguf"`). Fewer threads leave more of the CPU to a game but transcribe more slowly; Voxtype's GPU build needs few either way. |
| `transcribe_backend` | `""` | `""`, `auto`, `cpu`, `cpu_accel`, `vulkan` | Where the GGUF engine runs, written as its `gguf_backend`; empty leaves it to Voxtype (its GPU build uses the graphics card). `cpu` keeps speech-to-text off the card on the GPU build, for a game that fills it: measured on the reference machine, no VRAM instead of about 3 GB for each request, but 7 to 8 CPU-seconds instead of 0.35 and about a second longer, with the same transcript. Other engines ignore it. |
| `transcribe_languages` | `["en"]` | 1 to 10 language codes, as Voxtype names them (`en`, `fr`, `zh`) | `jarvis language add\|remove CODE`, or Listening in the chat's `/config`, changes it and refuses a language the speech model cannot hear (an English-only Whisper `.en` model hears only `en`), saying why. The only languages speech is heard in, the first preferred; see [which engine hears which language](#which-engine-hears-which-language). One language is pinned for the speech model; with several, Whisper takes them as its allowlist and the GGUF engine detects among all it knows. A pinned language is only a hint to Qwen3-ASR (the GGUF engine): speech that sounds French still comes out in French words. So Jarvis checks each transcript: one in a script none of the languages is written in (English heard as Chinese), or clearly in English, French, Spanish, Portuguese, Italian, German or Dutch when that language is not listed (two or more of that language's most common small words, and not one word of a listed language), is transcribed again in the first language when several are listed. One still foreign is dropped, as if nothing was said. English that names a song, a place or a person in another language keeps its English words and is heard; a reply that is only a title in another language can be dropped. With a Latin-letter language listed that this check does not know (Polish, say), Latin text is not judged. |
| `transcribe_short_window` | `true` | true or false | On the CPU, size Whisper's window to the clip (`context_window_optimization`): a short command takes 1.5 s instead of 6 to 12 s, but Whisper repeats itself or misspells a name more often. On the graphics card (Voxtype's GPU build) the full window is always used, as it costs almost nothing there. |
| `transcribe_early` | `true` | true or false | Start transcribing a request at a 0.3 s pause in it, while the end of speech (`end_silence_s`) is still waited for. When nothing more is said, that transcript is the request's and it is ready sooner; when you go on, it is dropped and the request is transcribed again once it ends, after the dropped run finishes (so a long pause mid-sentence can make that request a little slower, never faster than a new run allows). Jarvis runs at most one speech-to-text at a time for requests and yes-or-no answers, and a request only ever gets one transcript. Not in the follow-up window while you dictate, a meeting runs, other audio plays or PC audio held speech, since that speech would be dropped. Off in effect when `end_silence_s` is 0.3 or less. Costs a transcription each time you pause mid-request. |
| `transcribe_pin` | `false` | true or false | Hold the speech model's file in memory (`mlock`) for as long as the voice service runs, paused or not, so memory pressure cannot push it out and a request never waits for the disk to load it. It is taken on a thread after the microphone starts, so the start does not wait. Costs the file's size in RAM that nothing else can use, also while a game runs. Needs the service's locked-memory limit (`LimitMEMLOCK`) to be at least the file's size: `jarvis setup` writes the voice unit with `LimitMEMLOCK=infinity` and its 4G memory cap raised by the file's size (rounded up to whole GiB) while this is on, so run it after turning this on. Without that limit (the usual 8 MiB) Jarvis logs that and goes on without it. Only for a model Jarvis can find as a file (the same ones `jarvis doctor` checks). |
| `vocabulary_hint` | `true` | true or false | Prime speech-to-text with Jarvis's name and your artist names. |
| `hint_names` | `40` | 0 to 200 | Most artist names put in the hint (the hint also stops at 800 characters). |
| `listen_to_pc` | `false` | true or false | Also take requests heard in PC audio. `jarvis pc-audio on` or `off` applies the switch during a run. The voice prompt tells the model either way whether it hears PC audio, whose (`pc_audio_apps`) and how such a request is treated; the chat never hears it and its prompt leaves it out. On, the voice service also has `pc_audio_listen` (`safe`): asked what is said or played there, it listens (see `pc_audio_recall_s`) and gets the words as PC-audio data, as private as a file's text; a stopped program or a shell command after them is refused. Only your own request can use it, never a scheduled one, and only the voice service hears: in `jarvis ask` every listen is refused. A stop or speaking over Jarvis ends a listen at once. While PC audio is muted (the plugin's switch), nothing in it is heard and every listen is refused. |
| `pc_audio_apps` | `["discord"]` | list of app or process names | Whose playback to listen to. Jarvis mixes the verified streams of those apps and waits if none is available. An empty list selects all PC output. Use `jarvis pc-audio on --apps discord` for Discord only. |
| `pc_audio_name` | `""` | up to 40 characters | What the spoken acknowledgements and greetings call someone heard in PC audio, in some of their lines ("Yeah, Friend?"). Empty: "Friend". Your own name (`[owner] name`) is said in some lines after your own wake word. |
| `pc_audio_cooldown_s` | `5.0` | 0 to 600 | Legacy setting accepted for older config files. Requests now use a queue without a cooldown. |
| `pc_audio_recall_s` | `10.0` | 0, or 3 to 60 | With `listen_to_pc` on, how many of the last seconds of PC audio Jarvis keeps in memory, so that `pc_audio_listen` can tell you what was just said. 0 keeps none: it then listens only from when you ask, for 3 to 60 seconds. Nothing is kept while Jarvis is paused, PC audio is muted or Jarvis speaks, and a pause, a mute or the end of the stream drops it; it reaches the disk only while Voxtype transcribes it ([privacy](privacy.md)). |

### Which engine hears which language

`transcribe_languages` takes only languages the engine's model knows. Read from each model's own file
(`general.languages`) and from Whisper's language list, 2026-12-03:

| Engine and model | Languages | Hebrew |
|---|---|---|
| `gguf`, Qwen3-ASR 0.6B and 1.7B | 30: Chinese, English, Cantonese, Arabic, German, French, Spanish, Portuguese, Indonesian, Italian, Korean, Russian, Thai, Vietnamese, Japanese, Turkish, Hindi, Malay, Dutch, Swedish, Danish, Finnish, Polish, Czech, Filipino, Persian, Greek, Romanian, Hungarian, Macedonian | No. Voxtype refuses `language = "he"` for it ("language 'he' is unsupported"), and Hebrew speech comes out in Latin letters ("Shalom, mashalom"), which no check can tell from misheard English |
| `whisper`, a multilingual model (`large-v3-turbo`, `small`, `medium`; not the `.en` ones) | Whisper's own list of about 100, Hebrew among them | Yes: pinned to `he`, `large-v3-turbo` wrote a Hebrew clip in Hebrew script |
| `whisper`, a `.en` model (`small.en`) | English only | No |
| `cohere`, Cohere Transcribe | 14: English, French, German, Spanish, Italian, Portuguese, Dutch, Polish, Greek, Arabic, Japanese, Chinese, Vietnamese, Korean | No |
| `parakeet`, Parakeet TDT 0.6B v2 | English only | No |
| `parakeet`, Parakeet Ultra (a Parakeet TDT 0.6B) | 25 European languages | No |

To have Hebrew understood, use a multilingual Whisper model (the default, `large-v3-turbo`, is one; `small` is faster and less
accurate) and list the language second: `transcribe_languages = ["en", "he"]`. Whisper then detects which of the two was spoken. The
clips these rows were checked with were made with Kokoro and espeak-ng (2026-12-03): with `["en", "he"]` the
Hebrew one, said in an English voice, came out in Latin letters, so only your own Hebrew speech shows how
well it is told from English. Jarvis still speaks only the languages it has a voice for
(`set_persona`), so it answers a Hebrew request in English unless you ask for another one.

Captured PC-audio requests run in order as Jarvis becomes free. Up to 16 requests can wait in memory.
Named apps can submit requests while Jarvis is busy. Jarvis names the monitored apps when saying where
a request came from. Pausing or suspending clears the queue.
PC-audio requests are separate from the conversation that your microphone and chat share.
Ask by microphone to give the monitored sources the same tool access, or to revoke it. For example,
you can give the people in a monitored call authority to make requests. The `pc_audio_authority`
tool runs without a question, for your own direct request only. A grant is serious: it is refused when PC
audio had just played over the request (see Serious actions),
since a caller's voice played through the speakers can reach the microphone.
`jarvis pc-audio --authority on` (or `off`) sets the same grant from a terminal.
The explicit grant stays on until you revoke it, including across service restarts.
It applies only to the source configuration you granted. Any caller or recording played on those
sources can make requests during the grant. Requests heard earlier and scheduled requests use the
normal PC-audio policy. The audio still carries PC-audio provenance and uses the usual tool classes,
and a serious action (below) heard there is refused even with the grant. Under the
grant, callers may never change the volume, and may move, close or otherwise change a window, or
stop a program, only when a request heard in PC audio opened it ([what a call may do](privacy.md)). Only you
can change the grant or hand your words off to chat.
See [ADR 0031](adr/0031-pc-audio-authority.md).
See [the PC-audio ADR](adr/0003-pc-audio-is-not-the-owner.md) for the provenance rules.

You can also ask the voice service to switch to one of the listed voices by name or by describing it.
The `set_voice` operation changes `audio.voice` and takes effect with the next sentence synthesis.
Ask it to talk faster or slower and the same operation changes `audio.speech_speed` (0.5 to 3; a
speed past either end runs at that end), kept when the voice changes later.
Your spoken request or PC audio with an explicit authority grant can change it. Scheduled requests
cannot. Set
`set_voice = "deny"` in `[boundaries.classes]` to turn off voice changes by request.

### Languages heard and spoken

`jarvis language` lists the languages Jarvis hears (`transcribe_languages`), each checked against the
speech model, and the ones it speaks. `jarvis language add CODE` and `remove CODE` change the languages it
hears and restart the voice service; a code with a region (`pt-BR`) is taken without it. Jarvis knows which
languages a model hears from its own table, not from Voxtype: Whisper's list (none but English for a
`.en` or distil model), and from Voxtype 1.3.0's catalogue the Qwen3-ASR, Moonshine, GigaAM, Nemotron and
SenseVoice GGUF models (by file name, else by the file's architecture), Parakeet v2 and v3, SenseVoice and
Moonshine `tiny` and `base`. For any other model it cannot tell: it takes a code it knows and says so.
The last language cannot be removed.

Jarvis speaks English and, with a Kokoro voice, Kokoro's own languages (Spanish, French, Hindi, Italian,
Japanese, Brazilian Portuguese and Mandarin Chinese) with no setting: it replies in one when you ask. A Piper
voice speaks English only.

### RVC

Add each [RVC voice](models.md#rvc-voice-conversion) under `[audio.rvc.voices.<name>]`.
`jarvis voice` lists it as `rvc:<name>`. Restart the voice service after editing these
tables so spoken voice selection sees the new entries.

| `[audio.rvc]` key | Default | Range | What it does |
|---|---|---|---|
| `directory` | empty | absolute path | RVC WebUI checkout containing `infer/cli.py`. Required when any RVC voice is configured. |
| `python` | empty | absolute path | Interpreter with RVC's dependencies. Empty uses `.venv/bin/python` in the checkout. |
| `f0_method` | `"rmvpe"` | `"pm"` or `"rmvpe"` | Pitch detection. RMVPE needs its own weight file. |
| `timeout_s` | `20.0` | above 0, up to 120 | Time allowed for one sentence before Jarvis uses base speech. |

| `[audio.rvc.voices.<name>]` key | Default | Range | What it does |
|---|---|---|---|
| `model` | required | absolute `.pth` path | RVC v1 or v2 inference checkpoint. |
| `index` | empty | absolute `.index` path | Matching added retrieval index. Empty turns retrieval off. |
| `index_rate` | `0.75` | 0 to 1 | How much to blend from the index. 0 turns retrieval off. |
| `speaker_id` | automatic | integer, at least 0 | Speaker in a multi-speaker checkpoint. Omit to use RVC's default. |
| `pitch` | `0` | integer, −24 to 24 | Raise or lower the pitch by this many semitones. |
| `base` | `"kokoro:am_michael"` | voice setting | Kokoro or Piper voice that supplies the source speech. |
| `about` | empty | up to 200 characters | How the voice sounds, shown in the catalogue and to the voice selector. |
| `gender` | empty | `"female"` or `"male"` | Which pronouns Jarvis uses for itself in this voice. Empty gives none. |

Names are 1–32 lowercase letters, digits, hyphens or underscores and begin with a letter or digit.

### Custom BlueTTS voices

Add local BlueTTS style JSON files under `[audio.bluetts.voices.<name>]` (see
[ADR 0059](adr/0059-clean-speech-and-clone-voices.md)). `jarvis voice` and the web chat catalogue list each as
`bluetts:<name>`. Restart the voice service after editing these tables.

| `[audio.bluetts.voices.<name>]` key | Default | Range | What it does |
|---|---|---|---|
| `file` | required | absolute `.json` path | Local BlueTTS v3 voice style JSON file. |
| `about` | empty | up to 200 characters | How the voice sounds, shown in the catalogue and to the voice selector. |
| `gender` | empty | `"female"` or `"male"` | Which pronouns Jarvis uses for itself in this voice. Empty gives none. |
| `accent` | empty | up to 40 characters | Accent label shown in the catalogue (for example, `"British"`). |
| `espeak_voice` | empty | up to 40 characters | Optional espeak-ng voice for English phonemization (for example, `"en-gb-x-rp"`). Empty uses the voice file's own `espeak_voice` or `"en-us"`. |
| `gain_db` | automatic | −24 to 18 | Loudness trim in dB. Omit to use the voice file's own `gain_db` (or `0` when absent). |

### Custom Pocket TTS voices

Add local Pocket TTS `.npz` voice embedding files under `[audio.pockettts.voices.<name>]` (see
[ADR 0060](adr/0060-pockettts-local-voices.md)). `jarvis voice` and the web chat catalogue list each as
`pockettts:<name>`. Pocket TTS speaks English only; non-English replies automatically fall back to
`audio.fallback_voice` or a gender-matched installed BlueTTS/Kokoro voice. Restart the voice service after
editing these tables.

| `[audio.pockettts.voices.<name>]` key | Default | Range | What it does |
|---|---|---|---|
| `file` | required | absolute `.npz` path | Local Pocket TTS voice embedding archive (`voice_embeddings` + metadata). |
| `about` | empty | up to 200 characters | How the voice sounds, shown in the catalogue and to the voice selector. |
| `gender` | empty | `"female"` or `"male"` | Which pronouns Jarvis uses for itself in this voice. Empty gives none. |
| `accent` | empty | up to 40 characters | Accent label shown in the catalogue (for example, `"British"`). |
| `gain_db` | automatic | −24 to 18 | Loudness trim in dB. Omit to use the voice file's own `gain_db` (or `0` when absent). |
| `temperature` | automatic | 0 to 2 | Flow sampling temperature. Omit to use the voice file's setting (default `0.50`). |
| `lsd_steps` | automatic | integer, 1 to 16 | Flow-matching steps per latent frame. Omit to use the voice file's setting (default `6`). |
| `precision` | automatic | `"mixed"`, `"int8"`, `"fp32"` | ONNX precision mode (`"mixed"` uses `flow_lm_main_int8.onnx` with FP32 flow head and Mimi decoder). Omit to use the voice file's setting (default `"mixed"`). |

### Dictation and meetings

Jarvis follows Voxtype's own status with one long-lived `voxtype status --follow --format json --extended`
(read-only; it costs nothing while the status is the same) and reads what it last said, so asking never waits
for Voxtype. While your dictation is recording or transcribing, a wake word is ignored: no request, no
chime, and one `wake_ignored` event in the audit log. Dictation that starts while Jarvis is capturing a
request drops that request, but not the chime: it already played when the wake word was heard. Nothing is
transcribed, Jarvis says nothing more, one `wake_ignored` event with the reason `dictation started mid-request` is
recorded, and Voxtype's recording is left alone. While a Voxtype meeting runs (any `meeting_status` but
`idle`), or while dictation runs, no follow-up window opens. A status that is not known yet or cannot be read (an
older Voxtype without those options, a line that is not JSON, a status command that ended) never keeps Jarvis
from taking the wake word, but it does keep follow-ups off. A Voxtype daemon that is not running counts as no
dictation: the status command says so itself. Measured with
`tools/idle_check.py` on 2026-11-22 (Voxtype 1.3.0, daemon idle, 20 s): the follower and its Python parent use 0.0 % of
one core, against 2 to 3 ms of CPU for each plain `voxtype status` call and about 40 ms of CPU (0.2 to 0.4 s of
wall time) for each `--extended` one that polling would make.

### Speakers and other apps' speech

Jarvis knows only the apps in `pc_audio_apps` as PC audio. For those, with `listen_to_pc` on, it compares each
request heard at the microphone with the last 10 s they played: a request your speakers played into the
microphone is taken as PC audio, someone else's, and a serious action asked for by one that stays yours but
came within 10 s of PC audio is refused (#86). On speakers, speech from any other app (a video
in the browser, a game's dialogue) can reach the microphone, and Jarvis hears it as you: it can wake Jarvis
and ask for things. With headphones nothing reaches the microphone. On speakers,
PipeWire's echo cancellation removes everything the PC plays from the microphone before Jarvis hears it. It
is a change to your PipeWire setup, so Jarvis does not make it; to use it, save this as
`~/.config/pipewire/pipewire.conf.d/60-jarvis-echo-cancel.conf`:

```
context.modules = [
  { name = libpipewire-module-echo-cancel
    args = {
      library.name = aec/libspa-aec-webrtc
      monitor.mode = true
      aec.args = { webrtc.noise_suppression = false webrtc.gain_control = false }
      capture.props = { node.name = "jarvis-aec-capture" }
      source.props = { node.name = "jarvis-aec-source" node.description = "Microphone for Jarvis" }
    }
  }
]
```

Then run `systemctl --user restart pipewire`, set `audio.source = "jarvis-aec-source"` and run
`jarvis restart`. `monitor.mode` takes what the default output plays as the sound to remove, so no new output device
appears and every app keeps playing where it did. It removes Jarvis's own voice from the microphone too, so a
wake word heard while Jarvis speaks (`barge_in`) is more likely to be yours. `aec.args` turns off WebRTC's noise suppression and
gain control: noise suppression is on by default, and one practitioner found that noise suppression and gain
control together stopped the wake word from being heard at all
([FINDINGS.md](https://github.com/bluetooth47/agent-voice/blob/main/bench/FINDINGS.md)). Use a wired or
built-in microphone: after a WirePlumber restart the module can fall back to a Bluetooth headset's
microphone, which drops the headset to its low-quality call profile. Check the wake word, idle and while
Jarvis speaks, before and after the change. This setup was checked to load in PipeWire 1.6.9, not yet
measured on the owner's microphone.

**Warning:** when echo cancellation was applied on the maintainer's PC on 2026-11-21, the PC's sound output
broke and the change was reverted; the cause is not known yet
([#13](https://github.com/NecturaLabs/Jarvis/issues/13)). Before trying it, keep the way back at hand: delete
`60-jarvis-echo-cancel.conf`, run `systemctl --user restart pipewire`, set `audio.source` back to `""` and run
`jarvis restart`.

### Azure wake word

Jarvis can listen with an Azure AI Speech custom keyword model instead of LiveKit's `hey_jarvis`
([ADR 0010](adr/0010-azure-keyword-wake-word.md)). The model is a `.table` file you train in Speech Studio
(Custom Keyword) and download from the project's Models page. It runs on your PC: Microsoft's Speech SDK is
loaded only by a small helper that Jarvis starts with no network, so it cannot send anything to Microsoft.
The helper still runs as you, with your files and local sockets.

1. Put the SDK in its own environment (it is closed source, so it is never one of Jarvis's packages):

   ```sh
   uv venv --python 3.14 <data_dir>/azure-wake/venv
   uv pip install --python <data_dir>/azure-wake/venv/bin/python azure-cognitiveservices-speech==1.53.1
   ```

2. Keep the `.table` file outside the repository (for example under `<data_dir>/azure-wake/`) and switch:
   `jarvis wake azure --model <file>.table`. `jarvis wake livekit` switches back; `jarvis wake` shows which
   one listens. Each switch restarts the voice service if it is running.
3. With `audio.wake_engine = "azure"`, `jarvis doctor` checks the model file, the Python and that a namespace with no network can be made.

The keyword engine documents that a keyword is heard after silence ("at least 1.5 s" before the first one,
read from Microsoft Learn's custom keyword quickstart; not fetched again when this was written), and not in
the middle of a sentence. So the helper writes 1.5 s of silence into the engine's stream before the first
sample and again after each keyword, and the samples it reports leave that silence out. A keyword said
within 1.5 s of Jarvis ending its own speech or of the last wake word, or in the middle of a sentence, is
outside what the engine promises and may be missed; how often it is, with your models, is not measured yet.

If the Azure model cannot start, Jarvis says so in the log and listens with LiveKit's instead. The model's own
threshold decides, so neither `wake_threshold` nor `wake_thresholds` applies to it. An Azure model trained with "Containing single
keyword" also wakes on "Jarvis" alone; while one listens, a sentence in which Jarvis says its own name cannot
be spoken over.

## `[persona]`

| Key | Default | What it does |
|---|---|---|
| `name` | `Jarvis` | What the assistant calls itself, up to 40 characters. `jarvis setup --name` and the chat's `/config` set it. It is also dropped from the start or end of a request ("Jarvis, pause") and leads the speech-to-text hint. The wake phrase is fixed by the wake word model and does not follow the name. |
| `personality` | an AI assistant who runs this computer for the owner and helps with whatever they need | What it is, in one line of up to 2,000 characters: the prompt opens "You are {name}, {personality}." `--personality` and `/config`. |
| `traits` | composed and unflappable; polite and a little formal; a dry, understated wit, used sparingly; precise; candid; loyal to the owner's interests and boundaries | How it comes across: up to 8 traits of up to 100 characters each. They shape only how it says things: the prompt's rules on what it does and how long it answers come first. `--traits` and `/config` take them in one line, separated by semicolons (the defaults hold commas). |
| `address` | empty | How it addresses you now and then, such as `sir`, up to 30 characters; never in every sentence. Empty uses no form of address. `--address` and `/config`. |
| `tone` | empty | The setting before `traits`: still read as one more trait, and `jarvis doctor` says to move it into `traits`. |
| `addendum` | empty | Your own extra instructions, added to the system prompt. |

Every value is one line of printable text. `jarvis setup` writes only the flags it is given and refuses a value over
its limit, naming the key; the chat's `/config` has a Persona tab where Enter opens a value for typing, Enter saves,
Esc keeps the old one, and a value over its limit is refused on the row in plain words with nothing saved. A change
reaches the voice when the settings screen closes (the voice service restarts) and the chat the next time it opens.
Jarvis's pronouns follow its voice, in written and spoken replies: she/her in a female voice, he/him in a male one,
and the matching forms in a language whose words show the speaker's gender. A `personality` that says otherwise wins. Another voice changes them
from the next request on. A blend of both and an RVC voice without a `gender` give it none.
A style you ask for by voice ("talk like a pirate", `set_persona`)
still goes on top until you ask Jarvis to stop, and a reply language you choose has its own line. In that
language, after an action that did not go through, the reply ends with Jarvis's own sentence saying so. Only your
own request changes the style or the language, never a caller heard in PC audio (granted or not) or a scheduled
one, and the language changes only when your words name it: in English, in that language, or by its code in
capitals (`FR`).

## `[owner]`: who you are

Your own details, empty by default. Set the ones you want, or tell Jarvis in any words ("call me Robin", "my
birthday is in May") and it saves them here with `set_owner_details`. The details that are set are read into
every request's instructions, by voice and in the chat; an edit to this file reaches the next request without a
restart. This file is yours, in your config folder: it is never part of the repository.

| Key | Default | What it does |
|---|---|---|
| `name` | empty | What Jarvis calls you, up to 60 characters. |
| `pronouns` | empty | How Jarvis refers to you, up to 30 characters, such as `she/her`. |
| `birthday` | empty | Your birthday in your own words, up to 30 characters, such as `4 May`. |
| `about` | empty | One line you want Jarvis to know about you, up to 300 characters. |

Each value is one line of printable text. Jarvis saves only this section, keeps the rest of the file and its
comments, and changes it only on your own request: not on a request heard in PC audio or a scheduled one
(ADR 0039).

## `[sing]`: how Jarvis sings

Ask Jarvis to sing, in any words: the model writes the song as notes (words or syllables, pitches and lengths)
and the `sing` tool checks it in code before a sound is made: at most 64 notes and 30 seconds, pitches from C2
to C6. A song a little longer is sung up to its last whole word that fits and the model sends the rest as the
next call; one written higher or lower is moved into the range by whole octaves. Asked for a song more than once or on a loop, the model sets `times` (up to 50, all the passes together
at most five minutes): the song is made once and played that many times back to back, so every pass sounds the
same. The song plays like a reply, after what Jarvis said before it: say the wake word over it to stop it,
`jarvis hush` ends it, and nothing is sung while Jarvis is paused. The song is checked for its own wake word in
chunks of about 2.5 seconds, so a stretch that sounds like it is the only part that cannot be spoken over;
a repeated song is checked once, with the seam where one pass runs into the next, and guarded the same in every pass. The voice sings it itself. The chat window offers
`sing` while the voice service runs: the chat makes the song and hands it to the service, which plays it, so the wake word, `jarvis hush` and a pause stop it as they stop
a spoken reply (Esc in the chat does not stop a song already handed over), and the song's words show in the chat while it plays. With no voice service the chat does not offer it, and the model says singing needs the voice
(`jarvis ask` and the coding apps never offer it). The tool's class is `safe` and it counts as an action.
`sing = "deny"` under `[boundaries.classes]` switches it off.

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `engine` | `auto` | `auto`, `speech`, `soulx` | `speech` sings with the Kokoro voice: its words stretched to each note and moved to its pitch on the CPU (Praat), in a fraction of the song's length. `soulx` sings with SoulX-Singer, a singing-voice model, on the GPU for about two seconds a song, in the same voice; it falls back to `speech` when its files are missing or not the pinned release, it fails, it runs past 20 seconds or the request's time left, or less than 5 seconds are left to start it, and it stops at once when the song is stopped (the wake word, `jarvis hush`, a pause). `auto` is `soulx` when its files are installed ([models.md](models.md#singing)), else `speech`. |
| `device` | `0` | `0` to `15` | The Vulkan device SoulX-Singer runs on (`audiocpp_cli --list-devices` lists them). |

Jarvis sings in a Kokoro voice: the speaking voice when `audio.voice` is a Kokoro one, else `af_heart`. The song
is moved by whole octaves to suit that voice. Restart Jarvis (`jarvis restart`) after changing these.

## `[format]`

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `thousands_separator` | `","` | `","`, `" "`, `"'"`, `""` | What Jarvis puts between groups of three digits of a number's whole part, in every reply (the system prompt says so) and in the calculator's answers: 48 times 31 is 1,488. `""` writes none. The voice writes none for `" "` and `"'"` too, since a voice reads "25 000" as separate numbers. A calculator answer of more than 20 digits is given in powers of ten without groups. |

## `[clock]`

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `twelve_hour` | `true` | `true`, `false` | Say the time as "3:42 PM"; `false` says "15:42". |

The time is this PC's own clock and time zone; only the time in a named place asks Open-Meteo for that
place's time zone.

## `[weather]`: your home, for weather that names no place

Weather comes from Open-Meteo, which needs no account or key ([ADR 0007](adr/0007-outside-services-for-answers.md)).
A weather question that names no place uses your home; one that names a place looks that place up.

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `place` | empty | text | Your home's name, said back to you and looked up once per run when `coordinates` is empty. |
| `coordinates` | empty | empty, or `[latitude, longitude]` within 90 and 180 degrees | Your home's exact point; no place lookup is sent when it is set. |
| `temperature_unit` | `celsius` | `celsius`, `fahrenheit` | Units of every temperature: the weather's and the PC's (`pc_stats` and the chat's toolbar). |
| `wind_unit` | `kmh` | `kmh`, `mph`, `ms`, `kn` | Units of the wind speed. |

With neither set, Jarvis asks you to name a place.

## `[research]`: web search, pages and Reddit

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `searxng_url` | `http://127.0.0.1:8888` | an `http://` or `https://` URL on `127.0.0.1`, `localhost` or `::1` | The local SearXNG Jarvis searches through. |
| `results` | `5` | 1 to 8 | Results per search when the model does not ask for a number. |
| `page_chars` | `2800` | 500 to 50000 | Most characters of a page or Reddit thread passed to the model for a spoken request, within `agent.tool_text_chars`, counting each `<` or `>` as the four characters it is sent as. The chat reads up to its own `tool_text_chars`. |
| `reddit_comments` | `6` | 1 to 10 | Top comments read from a Reddit thread. |
| `read_ahead` | `2` | 0 to 3 | Results of a web search whose pages are read while the model reads the results, so a `web_read` of one needs no wait. Reddit threads are not read ahead. `0` turns it off. |
| `read_first` | `0` | 0 to 3 | Results a web search reads and gives the best parts of, with its list, when the call does not say how many (`read`); waits up to 2.5 s for them. |

Search needs the SearXNG container running; without it Jarvis says search isn't running, and everything
else keeps working. Search engines sometimes refuse a PC for a while (a CAPTCHA, a rate limit). When every
engine refuses, Jarvis says which ones refused and why rather than that nothing was found. SearXNG retries
them on its own later, so a Jarvis restart does not help. Each search logs which engines gave results and
which did not answer, by name, so a refusing engine shows in the logs (`jarvis.web.searxng`). To start it:

```sh
(umask 077; printf 'SEARXNG_SECRET=%s\n' "$(openssl rand -hex 32)" > deploy/searxng/.env)
printf 'SEARXNG_CONTACT_URL=%s\n' 'mailto:search@example.org' >> deploy/searxng/.env
docker compose -f deploy/searxng/compose.yaml up -d
```

`SEARXNG_CONTACT_URL` is optional: Wikipedia, Wikidata and OpenStreetMap answer only when it is
set, and see it in every request SearXNG sends them, so use any address that names no one. Without
it the other engines still answer.

It listens on `127.0.0.1:8888` only (`SEARXNG_PORT` in `.env` changes the port; change `searxng_url`
with it) and restarts with Docker unless you stop it (`docker compose -f deploy/searxng/compose.yaml
down`). The `.env` file is git-ignored. Reddit threads are found through SearXNG and read from the
Arctic Shift archive, a free copy of public Reddit that can lag behind it by a little.

## `[browser]`: the headless browser

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `idle_close_s` | `60.0` | 10 to 900 | Seconds after its last use that the browser closes, with its profile and anything a page saved. |

For pages `web_read` can't read (built by scripts) or that must be used (a search box, a button), Jarvis
drives a real Chrome through [agent-browser](https://github.com/vercel-labs/agent-browser) (Apache-2.0),
when the `agent-browser` program is on `PATH` and has its browser (`agent-browser install`). `chat.browser`
offers its tools in the chat (on by default) and `agent.browser` to speech and `jarvis ask` (off by
default). The installer requires the program and has it download its Chrome; while either setting is on,
`jarvis doctor` fails when the program or its Chrome is missing (without the program the tools are not
offered). The tools:

- `browser_open` opens an address a search in the conversation returned or you wrote (the same rule as
  `web_read`), follows a link the open page shows, or reads on in the page. It asks nothing.
- `browser_screenshot` (the chat only) shows you one screen of the page, and the model sees it too, as
  outside data, so it can check what it built. It asks nothing.
- `browser_preview` opens what Jarvis built; a `?query` or `#hash` after the path goes to the page,
  and `browser_open` opens the preview's own address in the preview without a search.
- `browser_act` clicks something on the page, or types up to 200 characters into a text box (never a
  password field) and presses Enter. It runs without a question
  ([ADR 0041](adr/0041-nothing-asks-before-an-action.md)); the audit log names the element, the site and
  the words (and where a link goes). Jarvis refuses an action when it cannot identify the link or name the
  full host. `[boundaries.classes]` can switch it off (`deny`).

The browser runs headless and muted, opens no window, and uses a throwaway profile and home folder in
`$XDG_RUNTIME_DIR/jarvis/browser/`: none of your browsers, cookies, logins or Downloads. Every connection it makes goes
through a proxy Jarvis runs on loopback, which reaches only public addresses on ports 80 and 443, so a
page cannot reach this PC (Strata, SearXNG) or your home network. The browser and `web_read` both
refuse connections when they cannot check this PC's own networks. Downloads, uploads, page scripts run by
Jarvis, cookies and other tabs are refused. It closes after `idle_close_s`, and when the conversation is
forgotten, so it uses nothing between requests; ask again and Jarvis opens the page anew.

Your own browser is separate. Ask Jarvis to open a page there and `open_url` hands the address to your default
browser (`xdg-open`): a result of a search Jarvis ran, or an address you wrote, http or https only. It runs
without a question. It runs only in your own request (never one heard in PC audio or run by a
reminder) and opens nothing while a fullscreen game is on screen. Jarvis does not know your own window
rules: one that sends the browser to another workspace is not checked. An address with a `$`, a sign-in or a
site name that is not plain letters, digits, dots and hyphens is refused. Unlike `web_read`, an address you
wrote may be on this PC or your network: it is your browser that opens it. It is offered whether or not `[browser]` is on, and
Jarvis neither reads nor drives your browser.
[ADR 0016](adr/0016-headless-browser.md) has the details.

## `[files]`: the folders Jarvis may read and write

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `read_roots` | `["/"]` | `~`, paths under `~/`, absolute paths | Folders whose files Jarvis may list, read and search (`list_dir`, `read_file`, `search_files`). The default is the whole PC: what is private (keys, tokens, logins, Jarvis's own state, `/proc`, `/sys`, `/dev` and `/run`) and hidden under home stays shut, as below. Name folders to narrow it; a `read_roots` you set replaces the list, so add `/usr/share/omarchy` (Omarchy's own skills and docs, read-only) when you narrow it. |
| `write_roots` | `["/"]` | the same | The default is the whole PC, with what is private, hidden, or a system folder still refused. Folders Jarvis may create files in, or replace, add to or edit them (`write_file`, run without a question), and preview a page built there (`browser_preview`). |
| `workspace` | `~/Documents/Jarvis` | `~`, a path under `~/`, an absolute path | Jarvis's own folder: always readable and writable whatever the roots say, and where a file written with a bare name or relative path goes. It is made mode 0700 if missing. It must be a real folder (not a link) of yours that nobody else can write to, under folders nobody else can write to or owns, root aside (unless sticky, like `/tmp`), else it is not used and `jarvis doctor` says why and which folder to `chmod go-w` (a group-writable `~` or `~/Documents` is refused even if the group is only you); it is judged again at every write. It may not be home, a hidden folder under home or inside one, hold or lie inside Jarvis's state or config folders, or use `..`. Inside it, hidden names are allowed (secret names and `.git`, `.hg`, `.svn` are not) ([ADR 0025](adr/0025-workspace-folder.md)). Also the folder `/export` in the chat saves to and where `pc_shell` starts (home if it is missing or a link when the command is prepared, and the run uses that folder). |
| `deny` | `[]` | shell-style patterns | More names (`diary*`), paths under home (`.config/app`, `~/Documents/private`) or absolute paths (`/data/finance`) never read or written, with what is inside them. A trailing slash or a leading `./` makes no difference. An entry that could never match (`..` in it, `~` alone, another user's `~name`) is refused when the config loads. |
| `hidden_allow` | the desktop's settings: `.config/hypr`, `omarchy`, `waybar`, `walker`, `mako`, `swayosd`, `kitty`, `alacritty`, `ghostty`, `foot`, `btop`, `fastfetch`, `jarvis` | paths under home, shell-style | The hidden files and folders directly under home Jarvis may read (`.config/app` and the like). Everything else hidden there (shell history, app logins, cookies, caches) stays shut; `[]` shuts them all. A hidden folder deeper down (`~/Projects/site/.git`) is not shut by this; secret names still are. |

A relative path (`notes.md`, `drafts/a.md`) means the workspace: `write_file` always writes it there, and
`list_dir` and `read_file` look there first and under home if nothing of that name is in the workspace.

`search_files` finds text, or file names by a glob such as `*.py`, in a folder and below it. It follows the same rules as
`list_dir` and `read_file`: only inside `read_roots`, never what is private or hidden and shut (the names of such files
never show up, in any mode), no link followed, and a file with a second name under home is passed over. Text is plain
unless the call says it is a regular expression, and one that could take forever to check (a repeat inside a repeat) is
refused. A regular expression is matched in a child of Jarvis's own Python that is stopped at the time limit,
since one slow pattern could otherwise hold Jarvis however long it takes. A search stops at 20,000 files, 256 MB read or 8 seconds, passes over files over 2 MB, skips `.git`, `node_modules`
and similar folders found on the way, shows at most 50 matches unless asked for up to 200, and says when it stopped
early. The text it shows is outside data, like a file read.

Whatever the roots say, Jarvis never reads or writes keys, tokens, password stores, browser profiles,
its own state and its own config folder (`~/.config/jarvis`, with your skills): `.ssh`, `.gnupg`, `.aws`, `.kube`, `.docker`, `.netrc`, `.env` files, `*.pem`,
`*.key`, `id_rsa*` and the like, any name with `secret`, `password` or `credential` in it, shell
history files and cookie stores, `~/.config/gh`, keyrings and browser profiles (the full lists are `SECRET_NAMES` and `SECRET_PATHS`
in `src/jarvis/pc/files.py`). Paths are resolved through links first, so a link cannot lead out of a
root or to a secret. The checked path is then opened one folder at a time without following a link, so a
folder swapped for a link in between is refused, not followed. A file under home or in the workspace with a
second name on disk (a hard link) is never read or added to, since that name could be a secret's or
outside the roots; elsewhere hard links are read as usual. Writing never touches a hidden file or folder (no `~/.bashrc`, no `~/.config`),
never overwrites unless asked to replace, and never makes a file executable.

Jarvis's own configuration files are read by `read_jarvis_file`, from a fixed list whatever the read roots
say (a file that `files.deny` keeps private is not offered to the model at all): `config` (this file), `strata_run_config`, `strata_profile`, `voxtype` (its own Voxtype settings) and
the two units (`voice_unit`, `strata_unit`). `files.deny` and the lists above still apply to them, a value
under a name such as `api_key`, `token` or `password` is hidden, and nothing is ever written: Jarvis does not
change its own configuration. `about_jarvis` tells it its version, model, settings and whether T3 Code is installed (plain facts first, then the paths and setting names to give only if you ask) without reading a
file.

A write is bound before it runs: the folders it would make and, for a replace, the old file. The write is
refused if any of that no longer holds when it runs: a folder it would have to make that was not bound, or an
old file that is not the one bound (a different size, inode, modification or change time, so a file swapped
for another of the same size is caught). A replace keeps the old file's read and write permissions, so a
private file stays private; it never carries an execute bit over. A file you made read-only is neither
replaced nor added to. Each name the audit log shows is on one line: a newline or another control character
in it becomes a � mark.

A file's text is data, like a web page (a shell command's output counts as one), and the model is told so.
Nothing asks before a write or a search ([ADR 0041](adr/0041-nothing-asks-before-an-action.md)), which is why
the hidden files under home stay shut unless you open them.

## `[privacy]`: what is kept, and for how long

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `keep_days` | `30` | 0 to 3650 | How many days Jarvis keeps what it recorded: the audit log, the shared conversation, the chat's own conversation and its archive, T3 Code's sessions, the session transcripts, the typed history, the shown pictures, the output recordings and the wake clips (`audio.keep_wake_clips`), never the voice library (`audio.keep_request_audio`). Each is deleted once it was last written more than that many days ago, when the voice service, the chat, `jarvis ask` or `jarvis acp` starts. The audit log drops its old events as it rotates too, and the chat archive as it saves. A current audit log whose first event is that old is moved aside first (never rewritten under a window that follows it) and then trimmed. `0` keeps everything for ever, as before this setting. Notes, reminders, the persona and your settings are never deleted by it. [Privacy](privacy.md) lists what is kept. |
| `transcripts` | `true` | `true`, `false` | Keep each session's transcript whole in `~/.local/state/jarvis/transcripts/` (0600), as Claude Code keeps its sessions: every request and its pictures, the model's thinking, words and tool calls, each tool's whole result and the reply, as it happens ([ADR 0036](adr/0036-session-transcripts.md)), with token-shaped secrets masked, without requests heard in PC audio or what a tool heard there. For your own requests only, Jarvis searches them (`search_transcripts`) and lists the newest eight in its prompt ([ADR 0037](adr/0037-memory-across-sessions.md)). Kept for `keep_days`; `/forget all` and `jarvis forget --everything` delete them. `false` keeps none and turns the search and the list off. |
| `audit_text` | `"full"` | `"full"`, `"digest"` | `"full"` logs what was said, replied and asked of a tool in words. `"digest"` keeps only the length and SHA-256 of each such text (a request's or reply's text, and the text in a tool call's arguments and result), the way what `write_file` writes is already kept. What the event is (its name, the operation, the verdict, times and counts) is kept as it is. A window that follows the log shows no words from it then; the conversation itself still holds them. |

`jarvis forget --everything` deletes everything Jarvis kept about you at once ([privacy](privacy.md#removing-it)).

## `[testers]`: tester accounts and their limits

Only the web chat's backend reads this section ([ADR 0061](adr/0061-testers-run-jarvis-on-their-own-computer.md)).
Every account has a tier: T0 has no limit, T1 is the default, and your own `--owner` account is T0. You give
an account another tier with `python -m jarvis.webchat --state-dir … --tier T2 <account>` or on the Accounts
page. A tier's five-hour window starts at the account's first call and ends five hours later; its week
resets at a fixed time set by the account's first use. The web chat and the CLI count against the same
limits. Tokens are the ones Strata reports for a call, prompt and reply together. [Testers](testers.md)
says what a tester sees.

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `reply_tokens` | `32768` | 256 to 262144 | The most tokens one gateway call may write (`max_tokens`, thinking included). A call that asks for more, or for none, is sent with this cap. |
| `warn_at` | `0.8` | above 0, below 1 | The share of a limit at which the CLI and the web chat warn the account. |
| `cached_weight` | `0.1` | 0 to 1 | What one prompt token Strata read from its cache counts as. A call whose answer gives no cached count counts every prompt token in full. |
| `upload_bytes_per_hour` | `2000000000` | at least 1 | Bytes an account may upload or Jarvis may write into its workspace per hour (2 GB by default). T0 has no limit. |
| `download_bytes_per_hour` | `10000000000` | at least 1 | Bytes an account may download from its workspace per hour (10 GB by default). T0 has no limit. |

Each tier's limits, in tokens. A window left out (`unset`) has no limit.

| Key | `[testers.t1]` | `[testers.t2]` | `[testers.t3]` |
|---|---|---|---|
| `five_hours` | `1000000` | `5000000` | unset |
| `week` | `12000000` | `60000000` | `120000000` |

## `[logging]`: the log files

Jarvis writes what it logs, as one JSON object a line, to `~/.local/state/jarvis/logs/<YYYY-MM-DD>/<HH-MM-SS>-<command>.jsonl`
(local date and time; folders 0700, files 0600), beside the journal, which stays as it was. One file for each
run of `run` (the voice service), `chat`, `acp` or `ask`. A record has `ts` (local time, with its offset, to the
millisecond), `level`, `logger`, `msg`, `process` (the command), `pid` and `thread`; inside a request also
`request` (an id), `session` (the transcript's), `channel` (`voice`, `chat`, `acp`, `ask`) and `source` (`mic`,
`pc`, `typed`, `job`); `exc` holds a traceback and any `extra=` field is its own key. Token-shaped secrets are
masked as in the audit log. The audit log is unchanged: it is the security record, these files are for finding
out why something happened. `jarvis logs --files` reads them: `--since 2h`, `--level warning`, `--request ID`,
`--limit N`, and with `--agent` one line of JSON. [Privacy](privacy.md) says what they hold.

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `level` | `"info"` | `"debug"`, `"info"`, `"warning"`, `"error"` | The least severe record the files (and the journal) keep. `JARVIS_LOG_LEVEL` overrides it. `jarvis restart` applies a change. |
| `max_file_mb` | `10` | 1 to 1000 | A file is closed at this size and the next record starts a new one, named for its time, in the same folder. A new local date starts a new folder and file too. |
| `keep_days` | `3` | 1 to 365 | How many date folders stay: today's and the ones before it. The older folders are deleted when a command starts logging and at each rollover, never on a timer. |

`jarvis forget --everything` and the chat's `/forget all` delete the log folder.

## `[boundaries]`: what Jarvis may do

Nothing asks before an action ([ADR 0041](adr/0041-nothing-asks-before-an-action.md)): a tool that is on runs,
and one you switched off (`deny`) is never offered. What refuses is code, never a question.

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `max_actions` | `30` | 1 to 10000 | The most side-effecting actions (playback changes, a file write) that run in any `actions_window_s`, counted across the voice service, the chat and `jarvis ask` together. One past it is refused, audited as `action_limit`, and Jarvis says why. Only actions that run count. Reads, searches and answers do not count. When the shared count file stays locked for 2 seconds, that process counts only its own actions for that one, and logs it. Each process's own count holds too, so an emptied or damaged count file does not lift the limit. |
| `actions_window_s` | `60.0` | 1 to 86400 | The window `max_actions` is counted over, in seconds. |

**Serious actions** ([ADR 0033](adr/0033-serious-actions-and-coding-commands.md)) are refused where Jarvis
cannot be sure the request is yours: heard in PC audio, made at the microphone while PC audio had just played
(#86; only with `audio.listen_to_pc` on, since that check compares against the PC audio Jarvis hears), or run
by a scheduled job. Otherwise they run. Serious are a power change (`pc_power`), granting PC audio
your tools (`pc_audio_authority`), and a shell command (`pc_shell`, `run_command`) that raises
rights (`sudo`), powers off or restarts, writes to disks or mounts, ends other programs or a login
session, deletes folders (`rm -r`), changes permissions on whole folders, pushes or throws away git
work (`git push`, `git reset --hard`), acts on GitHub (`gh`), publishes a package, pipes a download
into a shell, or runs Jarvis's own command for more than a report (`jarvis memory`, `jarvis forget`,
`jarvis ask`, a setting; `jarvis status` and `jarvis doctor` are not), wherever it sits in the command (a pipeline, `$( )`, an `if` block, after `timeout` or
`sh -c`). A command Jarvis cannot read for certain counts as serious. So does a request to run later
(`schedule_add`) set while words from a page, a file or a call's audio are in the conversation, or
heard in PC audio; a reminder never is. The list is a safety net, not a fence: a harmful command it does
not know runs.

With `audio.listen_to_pc` off, or PC audio muted, no echo check can run, and every microphone request counts as
yours, whatever else plays ([ADR 0056](adr/0056-no-refusal-without-an-echo-check.md)): a voice from your speakers
that says the wake word is then obeyed too.

Text from a web page, a file, a picture or a call's audio reaches the model marked as data, and the model is
told never to follow it, but no question stands between such text and an action the model chooses. Switch off
(`deny`) the tools you would not want steered that way before letting Jarvis read pages or listen to PC audio
you do not trust.

## `[boundaries.classes]`

A table from operation name to a class: `safe` (on: runs, as every operation ships) or `deny` (off: not
offered to the model at all). A name that is no operation of Jarvis's stops `jarvis run`, `ask` and `chat`
with an error, so a typo cannot leave an operation you meant to switch off on. A class from before schema 3
(`confirm`, `strong`) is taken out by the migration, so that operation runs. `memory_search = "deny"` also
stops Jarvis looking memory up with each request. `no_action`, `think_harder` and `stay_quiet` are how Jarvis
answers, not tools, and cannot be switched off. Example:

```toml
[boundaries.classes]
spotify_queue = "deny"
reddit_search = "deny"
```

Without editing the file: `jarvis tools` lists every tool with its setting (`run_command`, which only coding mode offers, included where `bwrap` is installed and `[coding.shell]` is on; naming it in `boundaries.classes` is valid either way), and `jarvis tools NAME on|off`
sets one (`default` puts it back as shipped); in `jarvis chat`, `/config` has a Tools tab where Enter, → or ←
turns a tool on or off. Either way the change is audited (`tool_class_changed`, with the old setting and where it was made).
The command restarts the voice service at once; the chat restarts it once, when its settings close, and, while a spoken request is under way, leaves a note that the voice service acts on once it is idle, also when the window has closed (the window says "They apply when Jarvis is idle"). An open chat
takes the change the next time it opens.

`/config` in the chat also sets the speaking speed (`audio.speech_speed`), whether it takes requests from PC
audio (`audio.listen_to_pc`), whether spoken requests get the headless browser (`agent.browser`) and when the
browser closes (`browser.idle_close_s`), marked "voice too": each change is saved and audited
(`setting_changed`), and the voice service takes them when the settings close.

## Opening a program

Jarvis opens a program only when you ask it to, in any words: one listed in `[apps]`, or, with
`[apps] installed = true` (the default), any installed program by the name the app launcher shows,
and any game installed through Steam by its name. Jarvis reads the installed programs from their
desktop entries and starts one as Omarchy's menu does (`uwsm-app -- <entry>`); it reads Steam's
games from Steam's own library files (`libraryfolders.vdf` and each library's `appmanifest_*.acf`,
Steam's tools such as Proton left out) and starts one as Steam's links do
(`steam steam://rungameid/<id>`). A launcher shortcut of a game wins over the game of the same
name. A name no program has opens nothing, and Jarvis hears the closest names. It opens on the
workspace you say, from 1 to 10, or in the background (Hyprland's special workspace `jarvis`:
running, out of sight until you show it); when you say none, on workspace 1. A game that takes
longer than 15 seconds to show a window, or that opens fullscreen, is left where it opens. Name a game
and Jarvis opens the game, not Steam, even when speech-to-text ran its name together. Nothing opens on
a workspace with a fullscreen game, or while one is on screen, since a game can crash when a window
opens beside it. A fullscreen window counts as a game unless it belongs to an installed program whose
desktop entry says otherwise, so a fullscreen editor or browser stops nothing. Nothing else opens a program: with Spotify closed, a request to play says so and
asks whether to open it.

Hyprland itself starts the program, with a `[workspace N silent]` rule so it does not take focus.
Jarvis then reads Hyprland's windows until one of the program's shows, up to 15 seconds, moves it if
it landed on another workspace, looks again a second later (some programs replace their first
window) and only then says where it opened. A program already open is not opened again; Jarvis says
where it is. A request heard in PC audio opens a program only under your grant, and only what such a
request opened may later be changed, moved, closed or stopped from PC audio. `open_app` runs without a question.

```toml
[apps.programs.spotify]
command = ["uwsm-app", "--", "spotify"]  # run as written, no shell; the Omarchy way to start it
window = "\\bspotify\\b"                 # matched, case-blind, with a window's class
```

| Key | Default | Allowed | What it does |
|---|---|---|---|
| `programs` | `spotify`, `terminal` (`xdg-terminal-exec`), `browser` (`omarchy-launch-browser`), `files` (Nautilus) | names of lowercase letters, digits and `-` (up to 32) | The programs `open_app` may start. Setting the table replaces the defaults; an empty table removes `open_app`. |
| `programs.<name>.command` | | 1 to 32 strings | The program and its arguments. |
| `programs.<name>.window` | | a regular expression | How the program's window is known: by its class, never its title, so a browser tab named after it is not taken for it. Only windows that were not open before it was started are moved. |

## Power: suspend, restart, shut down, log out

`pc_power` suspends, restarts or shuts down the PC, or logs you out, when you ask. It is serious: a request
heard in PC audio, one PC audio had just played over, or a scheduled one is refused. Ten seconds after the
request, a user timer runs `systemctl suspend`, `reboot` or `poweroff`, or `uwsm stop`, so Jarvis answers first
and you can still ask it to cancel. A cancel is never serious. One change waits at a time.

## Seeing what is running

Ask in any words what is running, or what uses the most memory or CPU, and Jarvis lists your running
programs (`find_processes` without a name, `safe`): each program once, with its processes added up, their
resident memory (shared pages counted in each process) and their share of the whole processor over the half
second or so it measures, its window's title and when it last started. Every listed program's window title
reaches the model, as data with the `process` origin, like the names. The list is
sorted by memory, CPU or newest (`sort`), shows 12 by default (`count`, up to 40) and says how many more run.
Another user's processes and the kernel's are left out; the programs Jarvis never stops (below) are listed
and marked ("some of its processes" when only part of a program is). A child running the same program as its
parent (a browser's tabs) counts as that program. Nothing
in this list can be stopped by its PID: to stop one, Jarvis looks it up by name first, as below.

`pc_stats` starts with what is near its limit, or that nothing is: a processor or graphics card at 90 °C or
more, memory, video memory or a disk 90% full, or more work than the processor's threads can run at once.
Its disks are the home folder's and the root's, one line each when they are different file systems, called "Home disk" and "Root disk" in the figures and "the home disk" and "the root disk" in the verdict.
Temperatures are in `[weather] temperature_unit`; hot is still judged at 90 °C. Sizes are in GB and MB, counted in steps of 1024 like file sizes. It names the three programs using the most memory and CPU as the list above does, so its answer is process
data too: like a listing, it counts as outside text for the rest of that request, and a shell command
(`pc_shell`) asked for in the same breath is refused; ask for it on its own. A plain question about the PC
that Jarvis answers without the model leaves the programs out.

## Stopping a program

Ask in any words to close, end or kill a program. Jarvis first
looks for the programs of yours that match the name you said (`find_processes`, `safe`): by the program's
name, its executable, the name it was started as (a Wine or Proton game's `.exe`), or its window's
class or title. It lists at most 8, folds a program's own child processes into it, and, when more than one
matches, reads them out and asks which; when none matches it says so and never tries a wider name. It then
stops the one you chose (`stop_process`), at once. It stops that exact process: if it ended and its PID went
to another program in between, nothing is stopped. It is asked to close (SIGTERM); a forced stop (SIGKILL) only when you
ask for one. Jarvis says whether it ended within 3 seconds.

In code, whatever the model says:

- `stop_process` takes only a PID that `find_processes` listed in the same request, never a name or pattern.
- A request heard in PC audio stops only a program one of its own requests opened (`open_app`, under your
  grant), never one of yours ([ADR 0031](adr/0031-pc-audio-authority.md)).
- A request that also read outside text (a web page, a file, a picture, Spotify names, a
  shell command's output, or such text remembered from earlier) stops nothing: ask again in a request of its own.
- A program matched only by one window's title (a browser tab's, say) is marked so, and Jarvis names that
  title and says all its windows close.
- A program with a window on the same workspace as another program's fullscreen game is not stopped
  (a game can crash when the windows around it change; what counts as one is told under `[apps]`), and neither is any program while Hyprland
  does not answer, since a fullscreen game cannot then be ruled out. The fullscreen program itself can
  still be stopped: a frozen game is a reason to.
- Only your own processes are listed. Never matched by name or stopped (and marked when every program is
  listed): PID 1, kernel threads, other users'
  processes and set-user-ID programs, processes another user started (or whose parent cannot be seen) and
  those in the login session's own scope (`session-N.scope`), Jarvis and the terminal or shell it runs in,
  the processes that started the desktop session, login shells, the `jarvis` and `jarvis-strata`
  services, and `systemd`, D-Bus, PipeWire, WirePlumber, Hyprland, Xwayland, `uwsm`, the bar (`waybar`,
  Omarchy's `quickshell`), `hyprlock`, `hypridle`, the desktop portals, the keyring, the polkit agent,
  `dconf-service`, the accessibility bus, `gvfs*`, `mako`, `swayosd-server`, `hyprsunset`, `walker`,
  `elephant`, `fcitx5`, Omarchy's own `omarchy-*` helpers, Voxtype and Strata. A name is checked in full
  (a program's executable, or a script's file name), not only its first 15 characters. The list, with the
  reason for each, is in `src/jarvis/pc/processes.py`.

## Reminders and scheduled requests

There are no keys to set. Ask by voice or in the chat: a reminder ("remind me to stretch in 20 minutes",
"every weekday at 9:00") is said when due, after the chime; a scheduled request ("pause the music at
midnight") is carried out then as if you had just asked, except that a serious action is refused, since
you may not be there. A time is minutes from now (up to a week) or a time of day today, tomorrow or on a
weekday; a job is once, daily, on weekdays, at weekends, weekly, or every 5 to 1,440 minutes. Ask what is set
to hear the list by number, and cancel one by its number or all of them. Times are said as `[clock]` sets.
The list also says how each job last ran and when: done (or said), stopped part way, declined (before
ADR 0041), failed,
missed, or started with the end not known (Jarvis stopped while it ran; it is never run again for that
time). So "did the 11 pm pause happen?" has an answer. A one-off job that ran is still listed this way
for a day.

Only the voice service (`jarvis run`) says them, between requests; the chat and `jarvis ask` say so when it
is not running. Due jobs wait while your Voxtype dictation or a meeting runs. A one-off reminder is still
said up to six hours late, and says how late; a scheduled request or a repeating reminder more than ten
minutes late (the PC slept, Jarvis was stopped or paused) is not done but shown as missed, and a repeating one
moves on to its next time. The jobs live in `~/.local/state/jarvis/schedule.json` ([privacy](privacy.md)); at
most 50, 200 characters each. A file written by a newer version of Jarvis is left as it is: this one sees no
jobs in it and refuses to add one, rather than writing over the newer jobs; so is one it cannot read (not
private, say), until you fix it. A damaged file is set aside as `schedule.json.bad-<UTC time>` as it is read,
and the jobs start empty.
A job whose time passed while the voice service was down is listed as overdue. Why it works this way is in
[ADR 0011](adr/0011-reminders-and-scheduled-requests.md).

## `[acp]`: Jarvis in T3 Code

`jarvis acp` ([ADR 0023](adr/0023-acp-front-end.md)) is what T3 Code starts for a Jarvis provider. It lists
the normal and coding modes as two models, each titled with its model's short name and described by what the
mode is for (T3 Code shows only the title). The short name is the run config's `model_name` (in a remote
client, `model.model`) without its quantisation tag, each word capitalised (`some-model-iq2_xs` is
`Some Model`; at most 26 characters, control characters dropped); `Normal ·` or `Coding ·` leads it when both
modes' names come out the same. A mode whose run config cannot be used is titled `Coding model not ready` (or
`Normal model not ready`); `jarvis model` says why. It also offers a
thinking effort that starts at the mode's `thinking` (`[chat]`, and `[coding.chat]` over it). A session in
coding mode works as the chat does in coding mode: the coding prompt, `[coding.chat]` over `[chat]`,
`coding.tools_off` and `coding.write_roots`. The project folder T3 Code opened the thread in is named in the
model's instructions, so "the project" or "this repo" means that folder; whether Jarvis may read or write
there is still `[files]`'s and `coding.write_roots`' to decide, so add the projects you code in to
`coding.write_roots`. Each tool call Jarvis makes, and how it ended, shows as a thought line beside the reply
(T3 Code's own tool display is not used; the call that carries the reply is not shown), so what was really done can be read next to what the reply says.
`jarvis acp --coding` makes coding mode the first choice. On the first request, the provider reloads the configuration and compares the resolved
`strata.run_config` and `strata.coding_run_config` paths. On a local Strata setup with a separate coding
run config, the first request uses the same switch as `/model coding` and reports the result; every later
request first checks that the server is still in coding mode (`jarvis model normal` or coding mode's idle
return may have moved it) and switches it back, or answers with why it cannot. With a
shared run config, it keeps the shared mode and uses the normal context limit. While it answers, the
voice service holds off automatic model restarts. An answer in the shared coding mode refreshes the
timer set by `coding.back_after_s`.

Each session's conversation is kept in `~/.local/state/jarvis/acp-sessions/` after every reply (the
newest 200), so when T3 Code starts a new `jarvis acp` for a thread it already had, after either one
restarts, the thread opens again with its conversation (`session/load`) and goes on. `/clear` in the
thread forgets the conversation and starts it afresh, as in the chat window; Jarvis offers it in T3 Code's
command list and runs it itself, without the model, also while a
stopped request ends; a prompt typed right after it waits for it and goes on from the cleared
conversation. With `chat.archive_keep = 0` no session is kept. After the chat's `/forget all`, a thread
that is open in a running `jarvis acp` forgets what it remembered before its next reply and keeps only what
is said after.

`jarvis acp` can show an announcement (a reminder) as soon as it is
made, once you turn `push_to_t3` on, by sending it into the newest open T3 Code thread of the project a session was opened in whose
provider runs `jarvis acp` or `jarvis acp --coding`, with T3 Code's own `t3 thread send`. The thread's turn comes back to `jarvis acp`
carrying a tag only Jarvis can make, and Jarvis answers it with the line itself: no model, no tool. A reminder on time is shown
without its "Reminder: " label, as "Jarvis: <what you asked to be reminded of>", in the pushed message, in
`jarvis acp`'s own line and in the chat window.

```toml
[acp]
push_to_t3 = false   # off until you turn it on; then true sends it into T3 Code at once, else it waits for your next message
t3_command = "t3"    # T3 Code's own program
t3_provider = ""     # the provider's id in T3 Code; empty finds it in T3 Code's settings
```

A message that starts with Jarvis's mark but whose tag is not valid is dropped (answered with a fixed refusal, never given
to the model), whether `push_to_t3` is on or not. Nothing is pushed, and nothing fails, when `t3` is not installed or no such thread exists: the line then
waits for the session's next reply. With `push_to_t3` on and `t3_command` not found on the path, `jarvis acp` logs one startup warning and
`jarvis doctor` reports that pushing is unavailable. Install T3 Code, point `t3_command` to its program, or turn `push_to_t3` off.
With it off, `jarvis doctor` still prints one quiet note when T3 Code is not installed (its program is not on the path and `$T3CODE_HOME`, else
`~/.t3`, is not a folder), recommending it and linking <https://github.com/pingdotgg/t3code>. `about_jarvis` tells the model the same
facts (whether T3 Code is installed, and whether `push_to_t3` is on and can work) so it can recommend T3 Code when asked.
These checks do not start T3 Code. If T3 Code delivers the announcement while the session is busy,
Jarvis shows it after the current reply or at the start of the next one.
Jarvis reads `userdata/settings.json` under `$T3CODE_HOME` (else `~/.t3`), and in it only
`providerInstances` (each one's `config.commandPath` and `commandArgs`), to find the providers that run `jarvis acp` or `jarvis acp --coding`
(`t3_provider`, when set, only picks one of them: a name that is not a provider running `jarvis acp` pushes nothing, and `jarvis doctor` says so).
`jarvis doctor` looks whether `$T3CODE_HOME` (else `~/.t3`) is a folder, to say how to add Jarvis, and, with `push_to_t3` on,
reads the same `providerInstances` to check that `t3_provider` names a provider that runs Jarvis. `t3` itself reads and
writes what it needs, started only as `t3 thread list --project <folder> --json` and `t3 thread send <thread> -`. Nothing else of
`~/.t3` is opened. The tag's key is a
private file in Jarvis's state folder. Creating or repairing it requires a regular lock file owned by
the user running Jarvis, with mode `0600`. Changes to `[acp]` take effect the next time T3 Code starts
`jarvis acp`.

## `[shell]`: an opt-in shell command (off)

`pc_shell` runs one shell command you say, as you, and only when you turn it on:

```toml
[shell]
enabled = true       # off by default
timeout_s = 30       # stopped after this (1 to 600)
memory_max_mib = 1024
cpu_percent = 100    # of one core; 200 is two
tasks_max = 256      # processes and threads together
```

A command runs at once, without being read out or asked about
([`[boundaries]`](#boundaries-what-jarvis-may-do)); `pc_shell = "deny"` turns it off. A serious one (see
there) is refused when PC audio had just played over the request. A request heard in PC audio runs nothing,
nor does a request that also read outside text (a page, a file, a picture, Spotify names, a program's
output, or such text remembered from earlier): say the command in a request of its own. A command's output
counts as file text as well, marked as data.

Each command runs once in its own `systemd-run --user --scope` unit (`jarvis-shell-<random>`, described
only as "Jarvis shell command", so the journal never holds the command), in your home folder, with the
limits above and no swap. `systemd-run` is told not to fill in `$VARIABLES` itself and gets only what it
needs to reach your user manager. The command runs behind `setpriv --no-new-privs`, so `sudo` and every
other set-user-ID program cannot raise its rights. Its environment holds only `PATH`, `HOME`, `LANG` and
`TERM`: none of Jarvis's own, so no token or key is passed on. It has no input. When it returns or runs out
of time, every process in its scope is killed and Jarvis checks that the scope is gone; if it cannot see
that, it says something may still be running. Jarvis keeps the first part of the output (`[agent]
tool_text_chars`, the same cap as a file read) with the exit status, as text from a program, not your
words. The audit log keeps the command, but only a digest and the length of its output.

**What it cannot stop.** A scope limits resources only. A command has all of your user's power:

- it can read, change and delete whatever your user can, and reach the network;
- it can start programs outside its scope and its limits through your user's own services
  (`systemd-run --user`, D-Bus), which outlive it.

Jarvis cannot check that the command is the one you said: speech-to-text does not write shell syntax, so
the model writes the command from your words, and nothing reads it back before it runs. Whether a
request is yours is decided by where the wake word was heard: speech from the speakers after you said
the wake word counts as yours unless the echo check finds it was played (#86). Turn the shell on only if
you accept that.

## The Omarchy bar plugin

`omarchy-plugin/nectura.jarvis` is an Omarchy shell plugin: a bar icon that follows what Jarvis is doing as it
happens, and a panel for everything you would otherwise type a `jarvis` command for. Omarchy's bar is part of
`omarchy-shell` (Quickshell), and the plugin runs inside it.

1. Link the plugin into Omarchy's plugin folder (use your clone's path), then put it on the bar:

   ```bash
   ln -s <your Jarvis clone>/omarchy-plugin/nectura.jarvis ~/.config/omarchy/plugins/nectura.jarvis
   omarchy bar put nectura.jarvis --section right
   ```

2. If you set up the older command module (`"id": "jarvis"`, `"type": "command"` in `~/.config/omarchy/shell.json`),
   remove that entry and its `~/.config/omarchy/bar/scripts/jarvis-status` link: the script it ran is gone.

3. After an update that changes the plugin, run `omarchy-restart-shell`. Omarchy's own plugin reload logs
   "Local plugin changed" but keeps running the code it first loaded
   ([omarchy#14459](https://github.com/omacom/omarchy/issues/14459)).

To take the plugin away, `omarchy bar remove nectura.jarvis` and delete the link.

**The icon.** Lit in the theme's accent while Jarvis listens, thinks, speaks or loads the model; in the urgent colour
when it cannot work or answers with something unreadable; dimmed while paused, stopped, or idle with the microphone
muted. The tooltip says the state.
Left click opens the panel, right click pauses or resumes, middle click hushes Jarvis while it thinks or speaks.

**The panel.**

| Part | What it shows and does |
|---|---|
| Header | The state in words, `Sandbox` or `Coding` when either applies, and the switch that pauses (lets go of the microphone and frees the model) and resumes. |
| Steps | Wake word, listening, thinking, speaking, the current one lit and pulsing while a request runs. Under them, what to do when something is wrong (a model server not answering, a missing model file, a lost microphone). |
| Chat, Log, Hush | Open `jarvis chat` or follow `jarvis logs` in a terminal (focusing the one already open), whether Jarvis runs or not; stop the speech now, while Jarvis thinks or speaks. |
| Announcements | The latest reminders and alerts Jarvis announced, with how long ago; a long one shows whole on hover. |
| Services | The voice service, the microphone, the model server (with whether the model is in memory), the web chat and automatic updates when they are installed, each with its state; the checks `jarvis doctor` makes, run every minute, list what failed with its fix, and **Check** runs them in full. **Restart** and **Stop** act on the service; Stop asks for a second click, and Restart is the highlighted button when something needs it. |
| Setup | Normal or coding mode, the voice (searchable) and the speaking speed. Voice and speed changes apply to the running speaker, as `jarvis voice` and `jarvis speed` do. The mark on the speed track is the default, and the button beside the value (or Enter on the row) goes back to it. |
| Setup: Microphone, PC audio | One switch each, at the bottom: off mutes that input alone. The model stays loaded, and the other input, reminders, announcements and the chat go on. A muted microphone is closed. Turning PC audio on when `listen_to_pc` is off turns that setting on, as `jarvis pc-audio on` does, which also lifts a mute kept from before. Enabling the listener takes effect while the voice service runs. The mutes outlast a restart (`~/.local/state/jarvis/mutes.json`). |

With Jarvis stopped, the panel offers **Start Jarvis**, the chat and the log, the services, the checks and the voice
settings. When Jarvis turns the bar away (it runs for another profile, or eight followers already are), the panel says so
instead of offering a start, and tries again every few seconds. A Jarvis that stops answering with its socket still open
(nothing on its status stream for 75 seconds, where it says it is alive every 30) shows as **Not answering**, with
Restart as the main button.

Keys, once the panel is open: `j`/`k` or the arrows move between rows, `h`/`l` along a row or change its setting,
Enter or Space acts, `p` pauses or resumes, `m` mutes or unmutes the microphone, `a` PC audio, `s` hushes,
`c` opens the chat, `o` the log, Escape closes. To open
the panel from a key of your own, bind `omarchy-shell nectura.jarvis toggle` in `~/.config/hypr/bindings.lua`.

**What it costs.** The plugin follows Jarvis over its control socket with `subscribe` and `"status": true`
(`src/jarvis/control.py`): Jarvis writes its status when it changes, so the bar shows a state the moment it starts
and nothing polls. Jarvis reads its status for the stream when the voice loop moves, a pause or resume lands or a
model load starts or ends, and otherwise every 10 seconds (every second while the model
loads), each read one `GET /models` to Strata that generates nothing. With Jarvis stopped, the plugin tries
the socket again after 2 seconds, then every 5: a missing socket costs nothing to try. One stream serves every monitor's bar. The
voice list and the speed are read with `jarvis --agent voice` and `jarvis --agent speed` when the panel opens, at
most once a minute, and after the panel changes them; the service states with one `systemctl --user list-units` when
it opens and every 10 seconds while it is open. A command that hangs is ended after 5 minutes, a check after 2. The
checks run every minute, the panel open or not, as `jarvis doctor --quick` at the lowest priority: about a second of
CPU time, with nothing generated, hashed or downloaded. The full `jarvis doctor`, which takes seconds, runs only
when you press **Check**.

Everything it reads is checked against what Jarvis can send and shown as plain text: an announcement holding
markup shows the markup, and loads nothing.

`tools/plugin_preview.py` captures the icon and the open panel in each state into PNG files, in a headless sway
with a fake Jarvis, so a change to the plugin can be looked at without touching the desktop or the running
Jarvis.
