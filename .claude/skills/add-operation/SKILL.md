---
name: add-operation
description: End-to-end recipe for adding or changing something Jarvis can do (a typed operation such as a new Spotify action or a PC operation), from the Operation and its argument schema through the policy check, the serious and owner-only refusals, audit, tests and docs. Use whenever an issue or request adds a tool the model can call or changes what an existing one does.
---

# Add an operation

Every action is a typed operation checked in code before it runs ([ADR 0002](../../../docs/adr/0002-typed-operation-policy.md)).
Nothing asks the owner before an action ([ADR 0041](../../../docs/adr/0041-nothing-asks-before-an-action.md)): a
call runs or is refused. Work through the steps in order; each has a done condition. The policy engine and any PC
operation are security-sensitive (`AGENTS.md`, Boundaries): they get a security pass and the `jarvis-reviewer`
agent before merging.

## Client operations

For the terminal client, describe the operation in `contracts/catalog.json`, name it in
`ORDER` in `cli-rs/src/tools.rs` and write it in the crate that runs it: `cli-rs/local/`,
`cli-rs/media/`, `cli-rs/documents/` or `cli-rs/gateway/`. `cli-rs/src/host.rs` picks the crate with
`media`, `document` and `local` in `cli-rs/engine/src/tools.rs`, and sends any other name to the
gateway. The engine itself handles `use_tools`, `todo_write`, `remember` and `no_action`. A remote
change lists its target arguments under `targets` in the catalog. The engine's checks before a call
are in `cli-rs/engine/src/agent/arguments.rs` and `cli-rs/engine/src/agent/dispatch.rs`. Keep the
names in `tools/audit_stats.py` current. The client has its own approval rules. Keep host
imports and host skills out of it. State the destination and the safe recovery
step. Preserve literal payloads, hash sensitive fields and name only real targets.

Test the real registry with a scripted model in Ask, Auto-accept, YOLO, read-only,
one-shot and editor sessions. Check untrusted folders, early refusals and stale
revisions. Measure the schemas with `tools/prompt_size.py --client --json`.
Run `cargo test --locked` in `cli-rs/`, and `tests/test_native_client.py`, which checks that the client
carries nothing of the host.
The remaining host registration steps apply only to host operations.
## 1. The operation

- Define it in the file of its group in `contracts/operations/`; `contracts/README.md`, Operations, says how. Its file is
  its group, whose summary says what its tools are for, so extend that when the new tool widens it. Take a limit or
  list that another contract holds from there (`{schedule.repeats}`).
- Build it with `Operation.of("name", self.run, {…})` in the owning module's `operations()` list, for example
  `SpotifyOps.operations()` in `packages/jarvis-host/src/jarvis_host/spotify/ops.py`. The names in braces of the definition go
  in the dict; `prepare`, `serious` and what else is code are keyword arguments. A limit the code needs too is read with
  `operationdata.limit`. The definition holds:
  - `offered` when not everyone has it: a channel, front ends, or a flag of `index.json` that must hold; the code that
    builds it stays free of such rules. Its place in the list goes in the `order` of `index.json`;
  - a name with its area prefix (`spotify_…`); never a name that delegates to another agent (one agent only);
  - a `description` the model reads: what it does and when to pick it, in one or two sentences;
  - `parameters`: a JSON schema object with `"additionalProperties": false`, an `enum` for every closed set
    (a `pattern` for a closed form: it must match the whole value, as `re.fullmatch` checks it), bounds for
    every number (`integer` or `number`), and a list as an array of flat objects whose keys are named;
    `validate_args` enforces it before the policy sees the call;
  - no class: every operation ships `safe` and the owner can only set it to `deny` (`boundaries.classes`,
    `packages/jarvis/src/jarvis/policy.py`), so whatever the tool can do, it does when called. Build its limits into `run`
    and the schema;
  - `contained` only when the effect stays inside the profile's own folders or the call only reads from
    the web ([ADR 0043](../../../docs/adr/0043-sandbox-environment.md)): in the sandbox, PC audio then runs it with
    no grant. Never on a PC operation, Spotify, the browser, files or the shell, or a serious call;
  - `"side_effect": false` only for a pure read (a request heard in PC audio without the owner's grant may still
    run it; a side effect is refused there);
  - `clamped`: the amounts (a volume, a count, a timer's minutes) that run at the nearest end of their range
    instead of being refused (owner, 2026-12-02), each with both a `minimum` and a `maximum`; never a number
    that picks something (an id, a PID, a listed number); add it to the pinned set in
    `tests/test_prompt_size.py`;
  - `concurrent` on a pure read that waits on the network, when its `run` is safe in several threads at
    once (shared state behind a lock): calls of one model message to such reads then run side by side;
  - `hashed` for arguments the audit log must keep only as a SHA-256 and a length, and `"audit_text": false` when a
    result can hold anything the owner can read (a shell command's output);
  - in the code, `serious` when some calls are serious (power off, a command that deletes or publishes): it returns why, or "".
    A serious call is refused when heard in PC audio, made just after PC audio played, or made by a scheduled job
    (ADR 0033, ADR 0041), and is marked in the audit log;
  - `targets` (ADR 0042): once outside text is in the request, a side effect is refused when a string argument
    that says what it acts on came from that text and not from the owner's words. The default is every string
    argument that is not an `enum` or `verbatim`; name only the ones that say what it acts on, and `()` for none
    (an id from a listing, a sandboxed command). A side effect with no target whose level or effect a page could
    set (power, a volume) goes in `by_effect` in `contracts/gate.json`; a target that is a path on the
    PC is named `path`, and a read that prints paths goes in `PRINTS_PATHS` in
    `host-rs/agent/src/calls.rs`, so a path it printed is
    not refused by its own text. `tests/test_outside_refusals_bench.py` fails until the new operation has its row;
  - an owner-only tool (one only the owner's own words, with no outside text, may use) calls
    `refuse_unless_owner` (`packages/jarvis-host/src/jarvis_host/pc/ownerrequest.py`) in its `run`;
  - `summary`: the action in a few words (`spoken_summary` in the code when it has to work something out), naming the exact target; the model hears it when the outcome is
    uncertain;
  - in the code, `prepare` (and `prepares` in the definition) when the call acts on "whatever is current" (the current song, the active device): it binds the exact
    target, so the audit log records the target the call ran on.
- `run` returns a `Result`; text from outside (Spotify names, web text) keeps its `origin` so it stays data. Raise
  `UncertainOutcomeError` when the call may or may not have happened: it is not retried.
- No shortcuts: a new operation gets no `shortcuts=` phrasing, keyword list or pattern over the owner's words
  ([ADR 0013](../../../docs/adr/0013-free-speech-no-new-shortcuts.md)). The owner says it in any words, so the
  description must tell the model when to use it; the shortcuts ADR 0004 already has stay as they are.

Each loaded schema adds to the request, and published tests find models pick less well as the list grows (#31
measures it for Jarvis). Before adding one, check whether an argument on an existing operation of the same area
does the job.

Design the tool so the wrong call is hard to write (the audit log's failed and refused calls came from tools that
broke these):

- A closed set is an enum (or a pattern), never free text; a list is an array of objects with named keys, never one
  string in a mini-language.
- A reference to an earlier result (a search result, a thread, a window) is the number the result printed, not text
  the model copies; a number names one result for the whole conversation (a second search goes on from the first's
  last number), and the checks on what it may open still run on what the number stands for.
- An error says the next step (what to change, or what to do instead), and a result that must not be repeated says
  so in its `note`.
- A slow operation says so in its description and keeps to a deadline, so the model neither calls it twice nor
  waits on it.
- The two or three lines that decide a call belong in the tool's own description (the model rarely reads a skill
  first); a skill holds a long, rare procedure. Every description is in every request, so cut as much as you add.
- Add one case for the tool to `tools/router_bench_cases.json` (`any_of` lists the calls that are both right).

Done when: the operation is in the registry `packages/jarvis-host/src/jarvis_host/app.py` builds, so the model's tool schemas carry it; the
tests below show it.

## 2. Tests (`tests/`)

Mirror the existing tests of the module (`tests/test_spotify_ops.py`, `tests/test_agent.py`, `tests/test_policy.py`):

- argument validation: a missing, extra and out-of-range argument are refused before `run`, except a
  `clamped` amount, which runs at the end of its range;
- a refused case (an owner `deny` override, a side effect heard in ungranted PC audio, a serious call from PC
  audio or a scheduled job) runs nothing and is audited;
- for `prepare`: the call runs on the bound target;
- the happy path, with fakes for the outside service (no network, no audio; `tests/conftest.py` refuses both).

Each new test is seen failing first (break the operation, watch it fail, restore).

For Web operations, capture the actual request (`tools/web_turn.py`) with the tool enabled
and denied. Check the rendered skill and all continued lines. Keep preview input
on the private origin. Test missing assets, stale references, and the shell refusal after
outside content. Bind workspace writes to the revision delivered to the model. Cover a
competing edit and restart before and after the write. Record only what the engine
observed and verify that the Files tab and shared artifacts expose no recovery state.
With the engine built, measure it with `uv run python tools/prompt_size.py --channel web --json`.

## 3. Docs

- `docs/configuration.md` `[boundaries.classes]` when switching it off matters to the owner; `README.md` "What it does today";
  `docs/plan.md` build status; `CHANGELOG.md` (Unreleased); a new ADR only for a consequential decision.

Done when: the affected tests (`uv run python tools/affected_tests.py <changed paths>`, then `uv run pytest -q -m "not local" <those files>`) and `uv run .lint/check.sh` pass (agents never run the full suite: CI runs `tools/check.sh`), `uv run python tools/check_docs.py` passes, and the `jarvis-reviewer` agent has no blocking finding.
