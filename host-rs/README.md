# Rust programs of the host

Programs that run on the computer that hosts Jarvis, never in the client testers install (`cli-rs/`).
This workspace is Linux only.

## `web`: `jarvis-web`

Holds Jarvis Web's address in front of the Python server
([ADR 0070](../docs/adr/0070-the-web-server-moves-to-rust.md)). `jarvisctl webchat serve` starts it when
`[webchat] server` is `rust` ([web chat](../docs/web-chat.md#the-rust-front)).

| File | Holds |
|---|---|
| `main.rs` | Start and end |
| `link.rs` | The private socket to the Python server and its messages |
| `door.rs` | Which requests are answered here, and those answers |
| `files.rs` | The page's files, one copy for everyone reading |
| `plain.rs` | HTTP/1.1, and passing a connection on byte for byte |
| `tls.rs` | TLS, HTTP/2 and HTTP/3 |
| `streams.rs` | One HTTP/2 or HTTP/3 request passed on as HTTP/1.1 |
| `head.rs` | Request and reply heads |

`link.rs` and `packages/jarvis-host/src/jarvis_host/webchat/front.py` are the two ends of one protocol.
Raise `PROTOCOL` in both when a message changes. The Python server refuses a program with another number
and serves alone.

## Checks

~~~sh
cargo fmt --all --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked
cargo build --release --locked
export JARVIS_WEB_PROGRAM=$PWD/target/release/jarvis-web PYTHONPATH=tests
cd .. && uv run pytest tests/test_webchat_front.py tests/test_webchat_http3.py
uv run pytest -p front_plugin tests/test_webchat_service.py
~~~

The last command runs one of the web server's own test files with the program in front. The `Host programs` workflow
(`.github/workflows/host-programs.yml`) does this for every test file that starts a server.
