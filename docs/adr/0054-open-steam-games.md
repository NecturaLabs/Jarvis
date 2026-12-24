# ADR: Open a Steam game by its name, read from Steam's own library files

**Status:** accepted
**Date:** 2026-12-09

## Context and problem statement

`open_app` opens a program from `[apps]` or, with `apps.installed`, any program with a desktop entry
(`host-rs/tools-desktop/src/entries.rs`). Steam writes a desktop entry for a game only when the owner asks it to make a
shortcut, so on 2026-12-09 a spoken request to launch an installed Steam game found nothing, and the
model offered to open Steam instead. The owner reported it as a failure. The PC had its games
installed across Steam libraries and no shortcut for any of them.

Steam keeps what it installed in plain text files in Valve's KeyValues format: `steamapps/libraryfolders.vdf`
lists the library folders, and each holds one `appmanifest_<id>.acf` per app with its id, name and
`StateFlags`. Steam starts a game through its own link, `steam://rungameid/<id>`, and the game's window
has the class `steam_app_<id>`. The manifests do not say whether an app is a game or one of Steam's
tools (Proton, its Linux runtimes, the redistributables); only Steam's binary app database does.

## Considered options

1. Read the library files, keep fully installed apps whose name is not one of Steam's own tools, and
   start each with Steam's link, as an installed program under `apps.installed`.
2. Ask the owner to make a desktop shortcut for each game in Steam.
3. Also read Steam's binary `appinfo.vdf` to tell games from tools by their type.

## Decision outcome

Chosen option: 1. Option 2 leaves every new game unopenable until the owner remembers to add a
shortcut, and option 3 parses an undocumented binary format that changes with Steam's releases, to
leave out a handful of tools whose names Valve does not change.

- `host-rs/tools-desktop/src/steam.rs` reads the libraries under Steam's data folder and `~/.steam/steam`, each folder
  once, and every manifest with `StateFlags` bit 4. Proton, Steam Linux Runtime and Steamworks Common
  Redistributables are left out by name. Files over 256 KiB or not UTF-8 are skipped.
- A game starts as `uwsm-app -- steam steam://rungameid/<id>` and is known by the class
  `steam_app_<id>`. `app.installed_programs` adds the games below the desktop entries, so a shortcut
  the owner made wins on a shared name. `apps.installed = false` turns both off.
- Everything else about `open_app` stays: the owner's own request (or PC audio with its grant), the
  workspace named or workspace 1, the refusal on a workspace with a fullscreen window, the 15-second
  wait for a window and the move of one that landed elsewhere. A game that opens fullscreen is never
  moved, so it stays where it opened.
- Jarvis never runs a game's files itself, never reads Steam's binary database and never changes
  Steam's settings.

## Consequences

- **Good:** every installed Steam game opens by its name, with no setup, and a new one as soon as
  Steam finishes installing it.
- **Bad:** a game slower than 15 seconds to show a window is said to be still starting and is not
  placed; a native Linux game whose window does not use `steam_app_<id>` is not seen at all, so it is
  said to be still starting too. A tool Valve adds under a new name would be listed as a game and
  open nothing. None of this has been run against a real game launch: the tests read invented library
  files, and the PC's own libraries were only read.

## Amendment (2026-12-10): Steam is not opened for a game

Asked for a game whose name speech-to-text had run together, Jarvis opened the Steam client. When the
owner's words sound like an installed game (letters and digits only, run together, at least 80% alike,
names of five letters or more), `open_app` now refuses Steam once and gives that name, so the model
opens the game; asked again, Steam opens. The name is given as Jarvis's own text, not as a program's: it
is close to what the owner said, and [ADR 0042](0042-outside-text-steers-no-side-effect.md) would otherwise refuse
the very call asked for. This reads the installed games' own names, never a list of
phrases ([ADR 0013](0013-free-speech-no-new-shortcuts.md)). Opening the client also says that no game is running
yet. The refusal on a workspace with a fullscreen window now covers games only
([ADR 0031](0031-pc-audio-authority.md), amended the same day).

## Related

- [ADR 0031](0031-pc-audio-authority.md): what PC audio may open.
- `docs/configuration.md`, Opening a program.
