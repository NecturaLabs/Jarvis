# jarvis-local

Local tools for the Rust client. The crate runs no model, gateway, browser or host
service. Its seven tool names are in `TOOLS`. It validates their arguments again
at dispatch. The caller controls which tools the model can see, strips agent-only
metadata from calls and applies the user's disabled-tool settings.

## Session setup

Construct `Local::new(folder, state, session, mode, editor)` with the project folder,
the private client state directory and a stable session ID. Use a fresh ID for a
new conversation. The Python client's 12 lowercase hex digits work unchanged.
IDs accept one to 128 ASCII letters, digits, hyphens and underscores. Reopening
an ID in a different project fails. Keep state outside the project.

- Call `is_trusted(&folder, &state)` before offering project tools. After explicit
  confirmation, `trust(&folder, &state)` records the canonical folder. Use
  `untrust` to revoke it and `trusted_paths(&state)` to list stored paths. Use
  `display_folder` to mask credentials in that list. The trust prompt must show
  the exact path. Construction never records trust.
- `allowed()` rechecks the bound folder identity and active permission mode.
  An untrusted editor can still use arithmetic. Omit project tools and guides.
- `preferences()` returns escaped `user` and `project` text and a `warnings`
  array. Only explicit trust permits project preferences. Insert these in
  separate Jarvis preference blocks.
- Modes are `ask`, `auto_edit`, `plan`, `read_only`, `yolo` and `yolofr`.
  Show a warning for either YOLO mode. Plan allows inspection. Read-only is
  fixed for the session. Editor YOLO skips command prompts only. Editor
  Auto-accept and YOLOFR use Ask. For a one-shot terminal in Ask, explicitly
  call `set_one_shot(true)` for automatic exact edits and no full replacements.
- `set_mode` clears session grants. Call `clear_grants()` on clear. Construct
  another instance on resume. `commands_approved()` reports a shell session
  grant. `unrestricted_local(name)` identifies only the five YOLOFR tools
  exempt from the model's tool-call limit.
- Set `set_timeout(Duration)` to the configured shell allowance, capped by
  the remaining request deadline. The default is 180 seconds. `set_budget`
  takes the model-visible character budget for pages, default 20,000.

## Running a request

1. Call `begin_turn()` once per user request and `user_words(text)` for the
   user's own words, including later steers. Supply conversation numbers with
   `remember_numbers(text)`. Neither call grants permissions.
2. When batching calls, invoke `begin_message()` once before **each** assistant
   message. Otherwise each call counts as a separate message. A read alongside
   an edit cannot authorize an automatic edit in the same batch.
3. Call `execute(name, &args, &outside, &cancel, &mut approve)`. The outside
   slice contains raw text from external sources such as web pages, attachments
   and remote files. The crate retains it for this turn and handles its own
   file and command results separately. For Auto-accept edits, use
   `automatic_file_command` to recognize simple file changes. When the
   request is unclear, `execute_reviewed` requires one exact approval for a
   file edit or mutating command in that mode. Do not feed local results back
   through the outside slice. Keep permission decisions in the UI.
4. The callback receives a JSON object with `kind`, `text` and `choices`.
   Path prompts add `path` and `directory`. Command prompts include the exact
   `command` and `mode`. Edits carry `path`, `mode`, complete `old` (null for
   creation) and `new`. Show the entire diff and escape terminal controls.
   Return exactly `once`, `session` or `deny`. Only choices in the prompt work.
   Decline when a preview cannot be displayed or the prompt is cancelled.
5. Deliver `model_text` intact. It wraps external text and appends continuation
   instructions. If a read page was dropped or shortened, call
   `discard_read(path)` before the next call. The raw `text`, `reference`,
   `entries`, `revision`, `next_offset` and `truncated` fields support citations
   and paging. `change` contains the exact before and after strings for local UI
   review. Keep it out of logs and model input.
6. Use `ok`, `reason`, `started`, `uncertain`, `ends`, `checks` and
   `tool_outcome` for reporting. A verified exit describes only a direct process.
   Shell pipelines stay unverified. Commands report `exit_code`, `exit_codes`,
   `changes`, the first 50 `changed` paths and `incomplete`. The receipt excludes
   arguments, output and paths. It is already written to the local audit log.
   Surface a false `audit_saved`. After `edit_denied()`, remove mutation,
   command, hosting and research tools for the rest of this request. Never
   redirect a denied local action to a service. Honor `commands_blocked()`
   even when the next command differs from the one refused.
7. Call `finish_turn(false)` after a completed reply, or `finish_turn(true)`
   for interruption. Until the completed reply is recorded, a restart keeps
   replay protection. `recovery()` returns `pending`, `uncertain`, `unresolved`
   counts, an action count, `recovering`, a safe summary and checks. Reopen the
   same session to reconcile matching project edits. An unconfirmed command
   blocks further commands. Inspect possible changes independently.

## Limits and verification

Commands run with the current account's access. Cancellation targets the
launched process group on Unix and asks Windows to stop the PID tree.
A detached process may survive, except where
`Local::confinement` is set (`confined.rs`, Linux): each command then has a sandbox and a process list of its
own, which ends with it. The client does not set it. File tools reject symlinks, junctions, binary
text and multiply linked file contents. A local edit can restore a matching
preimage for 24 hours. No shell operation has an automatic undo.

Run `cargo test --locked -j 2`, `cargo fmt --check` and
`cargo clippy --locked --all-targets -j 2 -- -D warnings` here. Tests use
private temporary projects and real local child processes. Cargo uses the
workspace lockfile at `cli-rs/Cargo.lock`.
