# Compare the Jarvis tester CLIs

[The matrix](MATRIX.md) maps the Python gateway client to named comparisons. It
separates offline comparisons from the remaining interactive, protocol, model,
voice, operating system and installation work. It excludes the owner CLI.

## Run

Use Python 3.14, Linux with working unprivileged namespaces and
`/usr/bin/bwrap`, and a disposable installed Python `jarvis` from this revision.
The runner imports only the Python standard library. It never installs or builds
a client. The reference command needs its own normal dependencies. A system
Python virtual environment with the entry point under `bin/` works, including
an editable install from this checkout. Use a standalone Rust executable built
for this machine. Pass executable paths, without shell commands or launchers.

From the repository root, set `PYTHON_JARVIS` and `RUST_JARVIS` to the absolute
paths of the two executables. Set `TMPDIR` to a private scratch area. Run these
commands serially under the local job limiter where applicable.

```sh
cd cli-rs
python -B -m parity.inventory
python -B -m parity --python "$PYTHON_JARVIS" --self-check
python -B -m parity --python "$PYTHON_JARVIS" --rust "$RUST_JARVIS"
```

Repeat `--case` to select workflows, for example `--case server --case trust`.
The runner lists choices in `python -B -m parity --help`. Exit 0 means the selected
comparisons matched. Exit 1 means a difference or violated baseline contract.
Exit 2 means invalid invocation or a run aborted by a setup, timeout or fixture
error. The first divergent step is often the cause of later state differences.

**Self-check uses Python twice.** It checks repeatability and the basic contracts
below. It supplies no evidence about a Rust implementation. For a parity report,
record both build identities, platform, exact command, selected cases, exit code
and failing steps. Never treat a selected subset as a full pass.

## What is compared

- Each [workflow](cases.py) seeds two fresh directories from the same synthetic
  files. For each step the runner waits for the reference to exit, then runs the
  candidate with the same literal argv and piped input. No shell or inherited
  environment is involved. State survives only within that workflow.
- [The runner](compare.py) mounts each tree at `/fixture` so absolute paths match.
  Every process has a private network, process and device namespace, read-only
  system and program mounts, an empty home, dedicated XDG directories, fixed
  locale, hash seed, terminal width and UTC clock zone. Audio endpoints are
  disabled. There is no inherited display, session bus, login or update environment.
  Missing isolation fails the run. The only sign-in file seeded is invalid JSON
  data for the credential schema. No usable credentials, gateway, microphone,
  browser, update or installer are required.
- The exit code must equal the fixture expectation even if both programs fail
  identically. Compare human stdout and stderr as bytes. For `--agent`, require
  one newline-terminated JSON object, empty stderr, command name, boolean ok and
  integer exit matching process status. Compare all fields, including diagnostics.
  For `status --json`, accept pretty printing. JSON key order and formatting do
  not matter. Array order, value types, duplicate keys and non-finite values do.
- Compare each resulting directory and file, including modes, relative paths and
  bytes. ZIP entries compare by ordered name and uncompressed bytes, ignoring
  container metadata. No other file formatting is normalized. Unexpected links
  or special files abort the comparison. The per-process timeout is 15 seconds.
  The runner removes the two scratch trees on completion.
- Use matching build defaults and available system utilities. Version strings,
  default server, CLI help layout and optional discovery such as Linux PDF support
  can differ by build or machine. The runner reports these differences.

## Maintain the evidence

Run `uv run pytest -q -m "not local" cli-rs/parity/test_parity.py` at the repository
root for the harness tests. They use the project's pytest and synthetic executables.
The offline runner and inventory checker need no pytest. The normal affected-test
selector scans the main tests directory, so run these tests explicitly.

When adding an offline workflow, add the same ID and seed name to the matrix.
Leave unverified work under a named `gap.` case with a fixture and a measurable
result. Never add live services or interactive sessions to the offline cases.
[The checker](inventory.py) reads Python syntax trees to validate references and
compare the matrix with parser declarations, slash dispatch and completions,
printed tools, literal operation names and ACP methods. Review changes to dynamic
factories and aliases by hand. Name coverage alone cannot verify behavior, test
quality, runtime availability or native platform support.

## Editor and tool coverage

[The test index](COVERAGE.md) maps comparison cases to individual Rust tests.
Check its references with `python -B -m parity.coverage_map` from `cli-rs`.
For an isolated editor check, run
`python -B -m parity.replay --python "$PYTHON_JARVIS" --rust "$RUST_JARVIS"`.
This starts a temporary HTTP server on loopback, signs both clients into a
synthetic account and runs each process to completion before the next. It
checks the Python baseline, Rust alone and both orders of session migration.
It checks that a resumed session stays silent, a disconnected or cancelled
prompt leaves no saved turn, and the next prompt preserves multiline text
and the position of a project file link. It also replaces the fixture login
and checks that the new account cannot replay the original conversation.
It never contacts a hosted model or a user account.

The strict comparison reports deliberate differences as well. The native
client creates a private lock file when writing trust, makes exports
owner-only on Unix and gives instructions for removing the installed client.
It keeps the shared login during removal. Agents must confirm memory
deletion with `--yes` even when only the `--agent` flag selects JSON.

## Additional loopback comparisons

Run these from `cli-rs` with the same paths and isolated environment as the
editor check. The document check uses the project's installed Python PDF reader.

```sh
python -B -m parity.decisions --python "$PYTHON_JARVIS" --rust "$RUST_JARVIS"
python -B -m parity.probes --python "$PYTHON_JARVIS" --rust "$RUST_JARVIS"
"$(dirname "$PYTHON_JARVIS")/python" -B -m parity.documents --python "$PYTHON_JARVIS" --rust "$RUST_JARVIS"
```

The first check compares file creation and whole-file review on acceptance,
cancellation, disconnect, expiry, conflicting edits and ambiguous replies.
The second compares human and JSON output, request routes and the previous
VAD cache. It substitutes fixture home paths and measured latency in reports.
The last creates and edits DOCX, XLSX and PDF files in both migration directions,
checks failed batches and verifies email removal in Office copies.
All scripts exit nonzero on a failed check. They use no real account or audio.
