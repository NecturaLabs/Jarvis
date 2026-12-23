# Jarvis terminal

Call `jarvis_terminal::run(initial, tx, rx)` on the thread that owns stdin and stdout. Run the core on a separate thread and send terminal events through `rx`. No other writer should print to the terminal during this call. Dropping the core sender ends the interactive loop.

## Resizing and scrollback

Interactive chat uses the terminal’s alternate screen to keep old chat rows
out of scrollback when you shrink the window. Use Page Up or the mouse wheel
to read earlier messages. On exit, Jarvis restores the shell and prints the
current conversation once. If the terminal disables the alternate screen,
resizing can still leave parts of the live display in scrollback.

During a drag, tmux can delay size notifications by 250 ms. Jarvis checks the
pane size with cursor reports until the pane settles. To check a resize fix,
capture the pane **during** the drag and again after exit. Check the draft,
the approval choices and the footer, then check that each reply appears once in
the pane’s scrollback.

## Working in a small terminal

The header appears at 12 rows in chat and settings, and at 15 rows during
approval. Below 38 columns the mark disappears. A verified update can also
take its place. The first folder review appears on its own. Trusting a folder
does not grant permission to run every command in it.

- Press ↓ to focus a setting, → to open it and Esc to return. In Config,
  press / to search and Ctrl+U to clear the query. Usage scrolls by limit.
  Each meter shows the amount and percentage used. For usage without a limit,
  T0 shows the amount and “Unlimited” beside an empty usage bar when space permits. Reset times use your
  local clock and include the weekday for the next six days.
- For a long approval, use Page Down to read the entire action. Resizing
  restarts the review. A click or shortcut selects a choice. Only Enter
  confirms it. Esc declines.
- Arrows in the draft margin point to hidden lines. Page Up scrolls the
  conversation. Click the jump hint or press Ctrl+End to follow new text.
- Running background checks stay visible until their final outcome arrives.
  Select one with Ctrl+P and the arrows, then press Delete to request a stop.
- Press Ctrl+P and use the arrows to select a pending item. Enter edits it,
  Delete removes it and Ctrl+Enter sends just that item now. Esc returns to
  your draft. Up on an empty input edits a pending item directly.
- During a reply, Enter queues `/compact [focus]`. Ctrl+Enter interrupts
  and compacts first. Esc dismisses suggestions before stopping a reply.
- Ctrl+O expands grouped file activity. Use `/steps` for individual results.
  Esc interrupts a reply and keeps the partial text and unsent draft.
- Ordinary Markdown lines flow together. Use two trailing spaces or a
  backslash for a hard break. A ↪ on a wrapped code line is a display cue.
  Dragging across that line copies the original code.
- The footer shows the current mode, then CTX, CPU, RAM, GPU and VRAM as
  space allows. Open `/status` for the full readings. CTX estimates the
  prompt, tools and retained conversation together. The size in `/resume`
  estimates the saved conversation alone. A tilde marks an estimated rate.

Shortcut names use the terminal foreground. The footer dims readings below
80%, uses yellow from 80% and red from 100%. With `NO_COLOR=1`, focus,
selection and Markdown still use markers or text attributes.

## Initial state and status updates

Pass a JSON object with `version`, `build`, `date`, `model`, `folder`, `effort`, `mode`, `title`, `session_id`, `history`, `slash_commands`, `voice` and `time_format`. A `status` event updates the supplied fields. Omit unchanged fields, especially `history`.

- `history` is an array of objects with `role` and `content`. Accepted roles are `user`, `assistant` and `summary`. For assistant messages, optional `timing` preserves the original elapsed time, rate and local clock. A changed session ID or an explicit history array replaces the conversation. Send `history: []` on clear. Keep the saved sessions in the core.
- `notice` says once, above the first prompt, what was wrong as the chat opened. A notice sent as an event instead can be read by the plain reader as the answer to the first command.
- Pass `input_history` once, as an array of strings from oldest to newest. An empty array enables saving with a fresh editor. The editor keeps the last 200 eligible drafts independently of conversation changes. Omitting the field disables save events and seeds recall from user turns for compatibility.
- `slash_commands` accepts command strings, pairs of name and description, or objects with `name` and `description`. A missing or empty list uses the built-in commands. `/help`, `/steps`, `/config` and `/options` run locally. `/exit` sends `exit`. Other commands, including choices made in Config, go to the core as `submit`. Echo persisted settings in `status`. Bare `/rename` prompts for a name and submits `/rename <name>` only after confirmation. Esc or an empty name cancels. The title uses the first nonempty line and fits 40 terminal cells.
- Permission values are `ask`, `auto_edit`, `plan`, `yolo`, `yolofr` and `read_only`. Read-only sessions cannot cycle. The core enforces every permission and expires grants. `shell_allowed` controls the session indicator.
- `time_format` accepts `12h` or `24h`. `while_working` accepts `steer` or `queue`. `followups` is an alias. `voice` accepts a state string or boolean. `ptt_recording` turns on the recording indicator. `no_voice` disables dictation.
- Set `trusted: false` before project trust is established. The plain reader waits for folder approval. The interactive editor hides the header and composer during the initial review. If `trusted` changes back to `false`, chat stays open and `@` file suggestions stop. Send `status` with `trusted: true` on success, or end the session on denial. Once trusted, a typed `@` looks up names under the absolute `folder`, respecting project ignore rules. If the display path is abbreviated, provide an absolute path to enable completion.
- Set `plain: true` or `screen_reader: true` for line-based prompts with speaker labels, numbered choices and no terminal art. Redirected streams, limited terminals such as `TERM=dumb`, consoles without VT support and terminals without a usable size or raw mode use the same reader. Redirected sessions decline approvals. The plain reader waits for an answer, error, exit or end-of-turn status after a request. It prints the final answer once. In the interactive editor `NO_COLOR` disables colour. Selections and active tabs still use reverse video.
- `branch`, `ci`, `tests`, `context_pct`, `spotify_linked`, `update` and `update_target` are optional. Only send a verified update target. The core owns all project, CI and account checks.
- On Linux and Windows, the interactive loop samples system resources every two seconds. Linux reads CPU, memory and available DRM counters. WSL readings carry a `WSL` prefix. Windows reads CPU time and physical memory directly. When graphics counters are available, it groups clients by engine and shows the busiest engine, preferring the adapter with the most dedicated memory. It omits unavailable readings. Disable this with `monitor_resources: false` or supply `resources`. Its keys `cpu`, `gpu`, `ram` and `vram` take a percentage or an object with `percent`, `used_gb` and `total_gb`. These inputs work on other platforms too.

## Messages from the terminal

| `type` | Fields and handling |
|---|---|
| `submit` | `text` contains expanded owner input. It can be empty with attachments. The core handles slash commands and `!` commands. |
| `input_history` | Append `text` to the private input history. Handle this event independently of the pending message queue. It never starts a turn or needs a reply. |
| `mode` | `mode` requests the next permission mode. Return the effective mode in `status`. |
| `cancel` | Interrupt the current turn. Complete it with `answer` and `cancelled: true` or `status` and `busy: false`. |
| `exit` | Stop the session and release pending operations. |
| `approval` | `id` matches the request. `choice` is the exact selected string. Treat null, missing, stale and unrecognized values as denial. |
| `steer`, `queue` | Each item has a unique `id`, `session_id`, `text` and `kind` (message, compact or command). A steer after streaming starts becomes `queue` with `front: true`. |
| `queue_edit`, `recall`, `send_now` | Edit in place with new `text`, remove or prioritize one item by `id` and `session_id`. |
| `job_stop` | Request a stop for one running check by `id` and `session_id`. A `job` event reports its state. |
| `interrupt_compact` | A typed compact entry to run before the rest of the queue, once the current turn stops. |
| `ptt` | Ctrl+G requests a dictation toggle. Set `ptt_key` to an unused key such as `c-r`, `f4`, `s-f5` or `c-space`. Supported names include F1 through F24 and navigation keys. Modifiers must match exactly. Reply with recording status and any transcript. Esc during idle recording sends `cancel`. |
| `choice` | Non-permission picker result with `id` and exact `choice` or null on cancellation. |

The editor sends an input history event for eligible lines when the user submits them, including typed slash commands. For a steer or queued item, it waits for a matching `accepted` event from the core. Pending edits, menu-generated commands, media, recognized secrets, marker labels and redirected input stay out of storage. Pastes longer than five lines or 500 characters stay available for recall in the current editor only.

A `submit` can carry an ordered `attachments` array. A pasted local path yields `{"path":"/absolute/file.png"}`. A binary clipboard item yields `{"mime":"image/png","base64":"…"}`. The UI excludes generated marker labels from owner text and prevents attaching to commands or follow-ups. It never opens those paths. The core must reject links and unsafe or changed paths, enforce source and prepared size limits, strip metadata, validate formats and model support, and sample video locally. Set `attachments: false` if this transport is unavailable. Set `vision: false` for a text-only model. With attachments disabled, terminal-pasted paths remain editable text.

Ctrl+V reads the clipboard on demand. Linux uses wl-paste or xclip. macOS reads one file URL, PNG or JPEG through the system AppKit bridge and uses pbpaste for text. Windows accepts Unicode text, one copied file, a registered PNG or an uncompressed 24-bit or 32-bit CF_DIB with a 40-byte header. For other image representations, paste a local file path. The terminal never decodes clipboard images.

## Messages from the core

| `type` | Fields and handling |
|---|---|
| `delta` | Append only when `accepted: true`. Other text waits for the final answer. |
| `progress` | Show the current `phase` above the composer. Optional `name` identifies the tool. `estimated_tokens` is cumulative for this response. A fresh `generating` phase without a count resets the estimate. Set `reduce_motion: true` in status for a static mark. |
| `compacted` | Show a receipt with the optional `summary`. Ctrl+O toggles details. |
| `tool` | Supply a human-readable summary in `text` and plain detail or a unified diff in `detail`. Supply `name`, a redacted `target` and `outcome` to group consecutive successful inspections. Other outcomes remain separate. The UI masks recognizable secrets and keeps the latest 64 results for `/steps`. |
| `answer` | Replace the live reply with canonical `text`. Empty text commits the accumulated stream. Set `literal: true` for direct command output. Optional `timing` overrides computed statistics. Otherwise `elapsed` in seconds, `tps`, `clock`, `blocked` and `cancelled` refine the footer. |
| `notice`, `error` | Display `text`. Errors end the turn and retain partial output. |
| `status` | Merge state. Set `background: true` for a refresh that cannot answer a pending command. Send `setting_saved` after a successful save and `model_selected` for a session-only model choice. Use `busy` for explicit turn boundaries when the core starts queued work. Return `status_text` for `/status` and `usage_text` or `usage` for `/usage`. Structured usage accepts `tier`, `paused`, `five_hours`, `week`, `upload` and `download`. Each window has `used`, `limit` and optional Unix seconds in `resets_at`. Untagged textual panel replies must arrive in request order. |
| `approval` | Include `id`, the full review text in `text` and an array of strings in `choices`. Prefer `["once","session","deny"]` or `["y","a","n"]`. Include the exact command or diff. An approval shortcut changes selection and Enter confirms. Long actions require paging to the end. |
| `picker` | An ordinary list such as models or saved sessions, with `id`, `text`, string `choices` and an optional zero-based `selected` index. Never use it for authorization. |
| `pending` | Replace the pending list with `items` for this session. |
| `accepted` | Echo the item’s `id` and exact `text` once when the core consumes a steer, queue entry or interruption, including after the previous answer. This removes that draft from pending messages. Spoken input without a matching draft is displayed without saving it to keyboard history. |
| `dictation` | Insert `text` into the draft without submitting it. |
| `exit` | End the session. |

## Dependencies

The crate uses Crossterm for input and terminal modes, pulldown-cmark for Markdown, unicode-segmentation and unicode-width for grapheme and cell boundaries, Jiff for local time, regex for filtering and masking, url for link validation, ignore for project completion and serde_json for the core interface. The three supported platforms use base64 for binary clipboard payloads. Windows uses clipboard-win for clipboard access and open for explicitly clicked web links.

Run `cargo test --jobs 2` and `cargo clippy --all-targets --jobs 2 -- -D warnings` in the crate or select `-p jarvis-terminal` from the enclosing workspace. These tests exercise synthetic terminal data and local fixtures without starting a client or model.
