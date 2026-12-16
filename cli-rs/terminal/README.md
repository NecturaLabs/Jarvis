# Jarvis terminal

Call `jarvis_terminal::run(initial, tx, rx)` on the thread that owns stdin and stdout. Run the core on a separate thread and send terminal events through `rx`. No other writer should print to the terminal during this call. The terminal stays in the normal screen buffer. It releases the current conversation to scrollback on exit. Dropping the core sender ends the interactive loop.

## Initial state and status updates

Pass a JSON object with `version`, `build`, `date`, `model`, `folder`, `effort`, `mode`, `title`, `session_id`, `history`, `slash_commands`, `voice` and `time_format`. A `status` event updates the supplied fields. Omit unchanged fields, especially `history`.

- `history` is an array of objects with `role` and `content`. Accepted roles are `user`, `assistant` and `summary`. For assistant messages, optional `timing` preserves the original elapsed time, rate and local clock. A changed session ID or an explicit history array replaces the conversation. Send `history: []` on clear. Keep the saved sessions in the core.
- `slash_commands` accepts command strings, pairs of name and description, or objects with `name` and `description`. A missing or empty list uses the built-in commands. `/help`, `/steps`, `/config` and `/options` run locally. `/exit` sends `exit`. Other commands, including choices made in Config, go to the core as `submit`. Echo persisted settings in `status`.
- Permission values are `ask`, `auto_edit`, `plan`, `yolo`, `yolofr` and `read_only`. Read-only sessions cannot cycle. The core enforces every permission and expires grants. `shell_allowed` controls the session indicator.
- `time_format` accepts `12h` or `24h`. `while_working` accepts `steer` or `queue`. `followups` is an alias. `voice` accepts a state string or boolean. `ptt_recording` turns on the recording indicator. `no_voice` disables dictation.
- Set `trusted: false` before project trust is established. Otherwise a typed `@` looks up names under the absolute `folder`, respecting project ignore rules. If the display path is abbreviated, provide an absolute path to enable completion.
- Set `plain: true` for numbered, line-based prompts. Redirected streams, `TERM=dumb` and consoles without VT support use this mode automatically. Redirected sessions decline approvals. The plain reader waits for an answer, error, exit or end-of-turn status after a request. It prints the final answer once. In interactive mode `NO_COLOR` disables colour.
- `branch`, `ci`, `tests`, `context_pct`, `spotify_linked`, `update` and `update_target` are optional. Only send a verified update target. The core owns all project, CI and account checks.
- On Linux, the interactive loop samples CPU, memory and available DRM counters every two seconds. Disable this with `monitor_resources: false` or supply `resources`. Its keys `cpu`, `gpu`, `ram` and `vram` take a percentage or an object with `percent`, `used_gb` and `total_gb`. These inputs work on other platforms too.

## Messages from the terminal

| `type` | Fields and handling |
|---|---|
| `submit` | `text` contains expanded owner input. It can be empty with attachments. The core handles slash commands and `!` commands. |
| `mode` | `mode` requests the next permission mode. Return the effective mode in `status`. |
| `cancel` | Interrupt the current turn. Complete it with `answer` and `cancelled: true` or `status` and `busy: false`. |
| `exit` | Stop the session and release pending operations. |
| `approval` | `id` matches the request. `choice` is the exact selected string. Treat null, missing, stale and unrecognized values as denial. |
| `steer`, `queue` | `text` contains a pending message. A steer after streaming starts becomes `queue` with `front: true`. The core owns delivery. |
| `recall` | Up on an empty busy draft returns a pending `kind` and `text` to the editor. Remove that pending entry from the core queue. |
| `interrupt` | `text` combines pending messages and eligible draft text with newlines. `includes_pending: true` means replace the pending queue with this combined request. |
| `ptt` | Ctrl+G requests a dictation toggle. Set `ptt_key` to an unused control key such as `c-r` to change it. Reply with recording status and any transcript. |
| `choice` | Non-permission picker result with `id` and exact `choice` or null on cancellation. |

A `submit` can carry an ordered `attachments` array. A pasted local path yields `{"path":"/absolute/file.png"}`. A Linux clipboard image or clip yields `{"mime":"image/png","base64":"…"}`. The UI excludes generated marker labels from owner text and prevents attaching to commands or follow-ups. It never opens those paths. The core must reject links and unsafe or changed paths, enforce source and prepared size limits, strip metadata, validate formats and model support, and sample video locally. Set `attachments: false` if this transport is unavailable. Set `vision: false` for a text-only model. Clipboard text and pasted file paths work independently of binary clipboard support.

## Messages from the core

| `type` | Fields and handling |
|---|---|
| `delta` | Append `text` to the current live reply. |
| `progress` | Keep `text` as a progress message. |
| `tool` | Supply a human-readable summary in `text` and plain detail or a unified diff in `detail`. Grouping, operation-specific labels and source snapshots belong to the core. The UI masks recognizable secrets and keeps the latest 64 results for `/steps`. |
| `answer` | Replace the live reply with canonical `text`. Empty text commits the accumulated stream. Optional `timing` overrides computed statistics. Otherwise `elapsed` in seconds, `tps`, `clock`, `blocked` and `cancelled` refine the footer. |
| `notice`, `error` | Display `text`. Errors end the turn and retain partial output. |
| `status` | Merge state. Use `busy` for explicit turn boundaries when the core starts queued work. Return `status_text` for `/status` and `usage_text` or `usage` for `/usage`. Structured usage accepts `tier`, `paused`, `five_hours`, `week`, `upload` and `download`. Each window has `used`, `limit` and optional Unix seconds in `resets_at`. Untagged textual panel replies must arrive in request order. |
| `approval` | Include `id`, the full review text in `text` and an array of strings in `choices`. Prefer `["once","session","deny"]` or `["y","a","n"]`. Include the exact command or diff. An approval shortcut changes selection and Enter confirms. Long actions require paging to the end. |
| `picker` | An ordinary list such as models or saved sessions, with `id`, `text`, string `choices` and an optional zero-based `selected` index. Never use it for authorization. |
| `accepted` | Send `text` when the core consumes a pending steer so it cannot be recalled or combined again. |
| `dictation` | Insert `text` into the draft without submitting it. |
| `exit` | End the session. |

## Dependencies

The crate uses Crossterm for input and terminal modes, pulldown-cmark for Markdown, unicode-segmentation and unicode-width for grapheme and cell boundaries, Jiff for local time, regex for filtering and masking, url for link validation, ignore for project completion and serde_json for the core interface. Linux uses base64 for binary clipboard payloads. Windows uses clipboard-win for text and open for explicitly clicked web links.

Run `cargo test --jobs 2` and `cargo clippy --all-targets --jobs 2 -- -D warnings` in the crate or select `-p jarvis-terminal` from the enclosing workspace. These tests exercise synthetic terminal data and local fixtures without starting a client or model.
