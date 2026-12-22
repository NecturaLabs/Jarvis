# ADR: Reuse a WebSocket for native model steps

**Status:** proposed
**Date:** 2026-12-19
**Amends:** [ADR 0062](0062-cli-split-inline-tui-and-server-side-wake.md)

## Context and problem statement

The Python CLI made a new HTTPS request for every model step, including steps after
local tools. It even described each ordinary step as connecting. The maintainer
requested a persistent WebSocket for terminal and ACP model traffic. Browser runs
already deliver their steps on one resumable stream and do not have this issue.

## Considered options

1. Keep an authenticated WebSocket for native model requests.
2. Pool the HTTPS connections but keep separate SSE responses.
3. Replace the terminal, ACP and browser transports together.

## Decision outcome

Use `GET /gateway/v1/chat/ws` for the Python terminal and ACP. Keep ACP's editor
transport on stdio and the browser's resumable event stream unchanged. The socket
carries JSON requests with increasing IDs and correlated results, deltas and
completion frames. No device, profile, prompt, or tool state crosses between
sessions.

Each model request checks the same device, account standing, limits and model
queue as HTTP. The gateway bounds message size, concurrent sockets and idle time.
Cancellation drops the socket. An interrupted generation is not replayed.
Only an older gateway that does not have the socket route falls back to HTTP.

## Consequences

- Tools can run on the client between model steps without a new connection.
- The gateway keeps idle sockets briefly. Old clients and gateways can be upgraded
  separately. An interrupted native generation is still not resumable.

## Related

- [ADR 0061](0061-testers-run-jarvis-on-their-own-computer.md) covers the signed-in
  device and the gateway's usage rules.
- `gateway_chat_socket.py` is the Python client; `cli-rs/gateway/src/chat_socket.rs` is the
  Rust client; `host-rs/web/src/api/gateway/chat.rs` and `socket.rs` answer it, and `gateway_socket.py` does where
  the Python server still asks the model server (ADR 0070).

## Amendment (2026-12-20): Native Rust client, in-band cancel, and bounded zlib framing

The Rust client (`cli-rs/gateway/src/chat_socket.rs`) also uses `GET /gateway/v1/chat/ws`,
pre-warms the socket on interactive startup once the gateway is reachable (generating zero
tokens), and falls back to HTTP/SSE on older gateways (including HTTP/1.0 servers and proxies).

Clients may opt into two backward-compatible extensions by sending
`X-Jarvis-Capabilities: cancel,zlib` on the upgrade handshake; gateways echo supported tokens
in the `ready` frame (`capabilities`). Clients without the header receive the unchanged v1
`{"type": "ready", "version": 1}` frame.

- **`cancel`**: sending `{"type": "cancel", "id": <id>}` cancels the active turn server-side
  (immediately closing the upstream Strata stream even mid-prefill via a socket watcher),
  releases the chat slot, and emits `interrupted` without closing the WebSocket, eliminating
  post-cancel reconnects and `503 busy` slot contention.
- **`zlib`**: large `generate` frames (>= 1024 bytes) may be sent as zlib-compressed binary
  WebSocket frames (`flate2` with `zlib-rs` on Rust, stdlib `zlib` on the host). The gateway
  enforces `MAX_CALL_BODY + 128` bytes on both wire and decompressed output so compressed
  payloads cannot exceed the request memory bound.
- **`TCP_NODELAY` and single-parse delta relay**: `TCP_NODELAY` is enabled on both client and
  gateway chat sockets; the gateway validates each upstream SSE JSON event once and forwards
  it directly inside the `delta` frame without a second parse or re-serialization, and reuses
  a local `httpx.Client` for loopback Strata relays.

On a sustained 50-step growing-context benchmark (8 KB to 155 KB per step, 80 deltas/step,
plus 3 mid-stream cancellations) between compiled `jarvis-gateway` and `jarvis_host.webchat`
(2026-12-20): loopback total time fell from 7,521.9 ms to 365.0 ms (median step 28.25 ms to
3.36 ms, post-cancel recovery 2,005.6 ms to 2.50 ms); over a 25 ms RTT / 25 Mbps WAN proxy,
total time fell from 7,523.1 ms to 2,618.3 ms, median time-to-first-delta from 110.92 ms to
29.92 ms (p95 149.25 ms to 31.35 ms), median step from 137.09 ms to 44.13 ms, uploaded wire
traffic from 5,690.5 KB to 130.2 KB (-97.7%), total wire traffic from 6,013.9 KB to 516.2 KB
(-91.4%), and TCP connections from 56 to 1.
