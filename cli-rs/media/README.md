# Native media for the Jarvis CLI

Keep one `Media` per trusted local session. The CLI checks project trust, tool
schemas, channel, permissions and cancellation before dispatch. Call `clear()`
when the project or session changes. Dropping the instance also closes workers
and the Bun server and removes their snapshots.

## Linux preview

The Linux client contains its own worker. It starts a separate copy of
the verified executable as `/worker` inside bubblewrap. Preview checks
for bubblewrap, agent-browser and Chromium. The worker runs only inside
the isolated mount layout. A missing dependency or failed launch blocks the
preview. Neither executable downloads a browser or connects to a running one.

After a successful direct build check, the trusted check runner may call
`bind_build(output)` with the relative directory it observed being built.
Never take the binding from model arguments. Without a matching source and
snapshot digest, the caller still gets measurements but assertions stay
blocked. Send the newest handle back on each action.

Treat preview text as outside data. Send any `images` only to a vision-capable
model for the current turn. Omit the bytes from history, audit, terminal
output and tool text.

## Serving and attachments

`serve_site` requests command approval for a specific static copy and port.
The callback returns `once`, `session` or `deny`. The CLI owns session grants.
Bun checks the loopback URL against the copied index before the previous
server is replaced.

`prepare` accepts an absolute local path or a MIME type and base64 data per
attachment. PNG, JPEG and BMP decode in Rust. GIF and WebP use local FFmpeg
for the first frame. Video needs FFprobe and FFmpeg with the seekable `fd`
protocol. The model receives four stills per clip. All frames are re-encoded
without source metadata. The terminal uses `submission` to keep the original
bytes from that same read for local storage. Only the derived frames travel to
the model. [Session storage](../README.md) describes retention and removal.

Run `cargo test -p jarvis-media` for fixture tests. They exercise the worker
protocol and loopback handler without opening a browser or using real media
devices.
