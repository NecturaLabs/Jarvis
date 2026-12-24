# ADR: An update brings built Rust programs, found by their sources and checked

**Status:** accepted
**Date:** 2026-12-22
**Amends:** [ADR 0070](0070-the-web-server-moves-to-rust.md), [ADR 0019](0019-install-and-update.md)

## Context and problem statement

Jarvis runs three Rust programs beside its Python: `jarvis-engine`, `jarvis-tools` and `jarvis-web`. Since ADR 0070
`jarvisctl update --apply` has built them where Cargo is installed, after the services started again. Without Cargo, or
until the build was done, Python did their work. That Python is about to be deleted, so an update has to bring the
programs to every PC, and a version without its programs must not be started.

Installs follow the branch `dev` and a release is a tag on it, so there is no version number to ask for. A program
names the digest of its sources, and a checkout can work out the same digest (ADR 0070). Builds are for x64 Linux only
for now, and must cost nothing (both the owner's decisions).

## Considered options

1. One GitHub release for each digest of the sources, with GitHub's attestation beside the archive.
2. One release whose files are replaced. This repository has immutable releases switched on, so files of a published
   release cannot be changed.
3. The artifacts of a workflow run. They need a login to download, and expire.
4. A package in GitHub's container registry. It would keep the releases page clean, but a first package is private until
   somebody makes it public by hand, and a download takes three requests of a protocol made for containers.
5. Building on every PC. It needs Cargo and takes minutes at every change.
6. Python's `sigstore` package for the check instead of `gh`. It adds about ten packages to every install for one check
   that GitHub's own program already does.

## Decision outcome

Chosen option: 1.

**Publishing.** `.github/workflows/publish-host-programs.yml` runs when a push to `dev` changes a source of the
programs. One job builds them and packs them with their licences, one attests the archive, one checks it as an update
does, and one publishes it as a prerelease named `host-programs-` and the first 16 characters of the digest. Only the
second may sign and only the last may write, and neither runs anything that was downloaded or built. Sources that
already have a release are not built again, and no other workflow waits for this one. The repository variable
`PUBLISH_HOST_PROGRAMS` has to be `true`, else it only builds.

The tag points to a commit of its own that holds a short text, not to the commit on `dev`: GitHub refuses a release by
a workflow on a commit that changes a workflow. The attestation and the text name the real commit.

**Finding.** `contracts/programs.json` lists the programs and their sources, for Rust and Python. Before an update moves the
checkout it reads the sources of the new commit from Git, works out their digest, and looks for a build in this order: on this
PC, on GitHub, with Cargo. The addresses are fixed in the code, whatever remote the checkout follows. The digest makes
a build right for a fork with the same sources too.

**Checking.** `curl` downloads the archive, its SHA-256 and the attestation, over HTTPS only. The SHA-256 shows a
broken download. Then `gh attestation verify` must confirm that the archive was made by that workflow file of this repository,
for `refs/heads/dev`, on a runner of GitHub's. A build that fails this is reported and written to the audit log, also when Cargo
then makes one. It needs no login, because the attestation is given as a file. Nothing is unpacked or run
before that. Each program must then say that it was built from the wanted digest.

**Putting in place.** A build lies in `host-rs/target/programs/<digest>/`, where it appears whole through one rename. The programs in
`host-rs/target/release/`, where Jarvis looks, are links through `programs/current`. Moving that one link switches all of
them. It moves right after Git has the new commit, before the environment is synced. The build before stays, also one that Cargo made
there, and a rollback moves the link back without a network.

**When there is no build:**

| | With Cargo | Without Cargo |
|---|---|---|
| Not published yet, GitHub unreachable, `gh` missing, or a failed check | Says why and builds from the sources, apart from the programs in use | Jarvis's update is refused before its checkout moves, with the reason |
| Another processor than x64 | Builds from the sources | Refused |

The services run until the programs are ready, so a refused update stops nothing, and the next one tries again. A build
is published only some minutes after a push, so an update in that time is refused without Cargo. Building with Cargo took 48 seconds
on the maintainer's PC.

**The first update.** A Jarvis from before this record stops the voice service and moves the checkout first, and asks the
new version afterwards. It waits a minute for the new version's `health` check, so that check has 40 seconds to download the
programs. If it cannot, the check fails and the old Jarvis goes back. On a connection too slow for that, run `git pull`
and `jarvisctl update --apply` in the checkout instead. With Cargo the check passes, and the programs are downloaded or built after the
services started. If the services do not start after that download, the old Jarvis goes back but does not know to
switch the programs, and Python does their work until the next update.

`install.sh` gets the programs for a new install, before it runs `jarvisctl setup`, and asks for `gh` where there is no
Cargo. A computer that only serves the model gets them too, because `jarvisctl` is one of them.

## Consequences

- **Good:** an install needs no compiler, and no version runs with programs of another one.
- **Good:** the services stay up while the programs are downloaded or built.
- **Bad:** an update can now be refused because of a missing build, where it went through before.
- **Bad:** an install without Cargo needs `gh` and `curl`. `gh` gets Sigstore's public keys from `tuf-repo-cdn.sigstore.dev` and
  `tuf-repo.github.com`.
- **Bad:** each change of the sources adds a prerelease and a tag. None may be deleted while a checkout with
  those sources may still come: GitHub never gives the tag of a deleted immutable release out again.
- An installed Jarvis looks for builds with the code it has. The repository, the workflow's file name, the names of the
  tag and the files, and the form of `contracts/programs.json` can only change in two steps, the first of which knows both.
- The attestation shows where a build came from, not that its sources are good. Whoever can push to `dev` can
  publish, as they can change Jarvis itself (ADR 0019).
- Unmeasured until the first publication: how long a push waits for its build, and the publishing step itself.

## Amended 2026-12-23: each build has the SHA-256 of its programs

Until now a program counted as whole when it said what it was built from, so a byte that went wrong later on the drive went
unnoticed. Now each build has a `SHA256SUMS` beside its programs, in the form `sha256sum` writes. It is written after the
programs and before the folder gets its name, and the published archive holds the same file. `jarvisctl update --apply` compares
the programs with it, also when there is no newer version, and gets the same build again if one byte is wrong. A build from
before this has no such file: it counts as whole, and the next `update --apply` writes the file. What Cargo builds in the
checkout has none.

The file finds damage. It does not stop somebody who can write to the folder: the attestation says where a download came
from, before it is unpacked.

## Amended 2026-12-23: a damaged program is not started, and the repair needs neither it nor Python

Python is about to go, and with it what takes over when the program behind `jarvisctl` is broken. So the script that starts
`jarvisctl` compares that program with its `SHA256SUMS`, and the host compares each other program before it starts it.

- **It starts nothing in place of a damaged program.** It names the command to run and ends with 127. The units of the voice
  service and the speech models have `RestartPreventExitStatus=2 127`, for another try would end the same.
- **It reads the program only when it has to:** when its size, inode or times changed since it was last found whole, and once
  after each start of the PC. What a drive loses while the PC runs is noticed after the next start. That costs less than the
  try with `--version` it replaces (median 6.6 ms for `jarvisctl --version`, 7.4 ms before), and 12 ms when it reads.
- **It calls damaged only what differs from its sums.** Where `sha256sum` itself cannot run, the program says what it is, as
  one without sums does. Sums that are empty or lack the program count as damage, for they are part of the build.
- **`install.sh --programs` repairs, in shell alone.** It works out the digest of the sources itself and takes, in this order:
  the right build if it is on this PC and only a link is wrong; the published build, fetched by a whole build that is kept
  (`jarvis-ctl repair`), else by the shell with the same checks as above; Cargo. Whole programs ask nobody.
- **A build changes places in one step.** The checkout runs the new build before the damaged one is moved away, and an update
  swaps the two with one rename. A stop, a kill or a full disk leaves the build that was in use, or the right one. Programs that
  Cargo made in `host-rs/target/release/` give way to links one by one, each of them whole. A drive that cannot swap two
  names gets two renames from an update, as before. When the second fails, the build that was there goes back.
- A repair deletes no other build, since a service may still use it, and it holds the lock of an update meanwhile.
- **`jarvisctl doctor` compares all of them** before it asks one for its version, and names the same command.

What Cargo builds in the checkout still has no sums, so damage to it is noticed only when it no longer runs.

## Related

- [ADR 0070](0070-the-web-server-moves-to-rust.md): the digest of the sources
- [ADR 0068](0068-one-contract-folder.md): where facts that both languages need live
- `programbuilds.py`, `hostprogram.py`, `update.py`, `host-rs/program/src/build.rs`, `tools/pack_host_programs.py`
