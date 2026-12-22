# ADR: Serve HTTPS for browser chat and bound profile tools' egress

**Status:** accepted 2026-12-08 as built; amended by [ADR 0070](0070-the-web-server-moves-to-rust.md) (a Rust program may hold the address)
**Date:** 2026-12-05
**Amends:** [ADR 0046](0046-browser-chat-profiles.md)

## Context and problem statement

The public web chat already reaches its hosts over HTTP/3. Direct browser clients need an
HTTPS listener to negotiate QUIC. Profile Coding commands and the headless browser need public
HTTP access while keeping host services and browser profiles private.

## Considered options

1. Add loopback HTTPS, reuse the app's existing request handler, and mediate egress through
   the existing public-address proxy.
2. Require a separate reverse proxy on every installation and keep profile commands offline.
3. Give profile commands direct network access and let the host firewall enforce destinations.

## Decision outcome

Use option 1. `webchat/transport.py` serves HTTP/3 on UDP and HTTP/2 and HTTP/1.1
over TCP TLS. It translates requests for the existing application handler. The public edge
negotiates its own transport and can forward to an independently configured loopback origin.

The command's network namespace reaches the public-address proxy through a private Unix socket.
The proxy checks destinations and limits connections and bytes. The written agent's browser has
its own temporary profile, uses the same address checks and closes after each request.
Chromium and agent-browser come from the host's executables and see the worker's filesystem view.

## Consequences

Direct clients need a trusted certificate and UDP to use HTTP/3. Profile commands can reach public
sites only through the proxy. Sites requiring unsupported protocols can be unavailable.

## Related

- [Browser chat setup](../web-chat.md)
- [ADR 0016](0016-headless-browser.md)
