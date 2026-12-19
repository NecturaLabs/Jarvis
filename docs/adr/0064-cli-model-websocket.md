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
- `gateway_chat_socket.py` is the client; `gateway_socket.py` is the upgrade and
  frame handler on the host.
