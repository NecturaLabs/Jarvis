# ADR: Write what Rust, Python and the web page share once, in `contracts/`

**Status:** accepted 2026-12-22
**Date:** 2026-12-22

## Context and problem statement

Jarvis is written in three languages: the terminal client in Rust, the server and voice in Python, the web page in
TypeScript. A count on 2026-12-22 found 66 rules that two or three of them wrote by hand: limits, option lists,
labels, error codes, message shapes and wording. Nothing noticed when one copy changed, and more than half already
differed. The page showed 50 tasks of a list that holds 20. Rewording one server sentence would have switched off
a retry in the page.

Parts of the host move to Rust over time, so the shared facts need a home that outlives the Python code.

## Considered options

1. Plain JSON and Markdown files in a top-level folder. Each language reads them itself.
2. One language as the source, and a generator that writes the others' copies.
3. Leave the copies, and test that they are equal.

## Decision outcome

Chosen option: 1. All three can read JSON when they are built or start, so no copy exists that could be stale, and no
generated file has to be committed. [`contracts/README.md`](../../contracts/README.md) lists the files.

- The client embeds files from it through the crate `cli-rs/contracts` and reads most values at compile time. The
  release still carries no host code: the files hold no paths, commands or models of the host. The engine
  (`cli-rs/engine/`) takes its tool catalog and the opening text of its prompt, `contracts/guides/system.md`, from
  the same crate.
- Python reads the JSON files it needs once at import. `jarvis/contracts/` holds relative links, one for each of them,
  because the build backend copies what a link points to but does not follow a linked folder. The web worker's sandbox shows the
  package and `contracts/` in the same places as the checkout, so the links hold there.
- The page imports the files when it is bundled, and takes its types from them.
- Where more than one language runs a rule, such as when a burst of speech ends or how a reset time reads, each keeps
  its code. A file in `contracts/cases/` gives inputs and answers, and the tests of each side that has the rule run it.
- When the copies differed, the terminal client's behaviour won unless the other side was clearly right. The
  changelog names each change a user can see.
- `contracts/messages.json` gives each message between two parts by example. The page's types come from it, and
  every test checks the events of a run and the messages of the listening and gateway sockets against it
  (`tests/messages.py`).
- `tests/test_contract_copies.py` refuses a shared number, option list or sentence that is typed into code again, and
  any sentence of five words and 30 characters or more that two of the languages hold.

Two rules keep more than one implementation without a shared answer: how Markdown becomes a page, which a shared
artifact's page does more simply until the server moves to Rust, and rough running times on the page ("42 min").

Two kinds of copy stay, each held by a test. Python's `Literal` types need their values in the code for the
type checker. The Omarchy panel's `Model.js` runs from its own folder and cannot import the files.

## Consequences

- **Good:** a limit, label or message changes in one place, and a missing name fails the build or the import.
- **Good:** the page and the client can be checked against the server without starting it.
- **Bad:** a change in `contracts/` rebuilds the client in CI, and selects the tests of everything that reads the file.
- **Bad:** the web service must restart in the same moment as its checkout moves to this change. A server started from
  the old code shows its new workers no `contracts/` folder.
- **Bad:** JSON has no comments, so a limit's reason stays beside the code that uses it.

## Related

- [ADR 0061](0061-testers-run-jarvis-on-their-own-computer.md): what the client may carry
- [ADR 0065](0065-native-client.md): the native client and its embedded catalog
- `contracts/`, `cli-rs/contracts/`, `packages/jarvis/src/jarvis/contract.py`, `webchat-ui/`
