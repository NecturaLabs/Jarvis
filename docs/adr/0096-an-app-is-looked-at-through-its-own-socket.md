# ADR: Look at a served app through a socket of its own command

**Status:** accepted
**Date:** 2026-12-26
**Amends:** [ADR 0091](0091-commands-run-beside-a-web-chat.md), where nothing but the command itself could reach its server

## Context and problem statement

Since ADR 0091 a server can run beside a Web chat. Each command has a network of its own, so nothing else reached that server.
`browser_preview` showed only a folder of files, and Jarvis could not look at an app that needs its server. The owner wants
Web to do what the terminal client does, and nothing that a Web user does may leave the sandbox of their account.

## Considered options

1. Have the command listen on a port of this computer.
2. Give all commands of a chat one network, and the browser too.
3. Lead a Unix socket that belongs to the command to one port inside its sandbox, and let only the preview's browser use it.

## Decision outcome

Chosen option: 3. With option 1 a Web user could take a port that a program of the computer uses, and every account and program on it could
reach the app. With option 2 commands share a way out, which is judged command by command, and the browser would get one.

- `run_command` takes `port`, from 1024 up. Such a command always goes on in the background, two in a chat at most.
- The engine makes the socket in a folder that only this chat's engine and tools see. It gives the command's sandbox the open
  end alone. The small program that starts each command there leads each visit to the port, and the command itself gets neither the
  socket nor the folder. The socket is named after the command and its port, and goes when the command ends.
- `browser_preview` takes `task`, the ID of the command, and `path`, an address on its server. The browser is a new one. Its proxy
  opens that socket for `127.0.0.1` with that port, refuses every other host and port, and never dials the port on this
  computer. A name that is a link or no socket is not opened. Web sockets of the page go the same way.
- What the page says is text from the web, as in any preview.
- The page sees the browser of Jarvis only. The user gets no address for the app.

## Consequences

- **Good:** Jarvis can click through what it builds with a server, before it says that it works.
- **Bad:** an app of two servers works only if one command starts both and the page needs only the one with the port. A page that loads
  fonts or scripts from the internet shows without them, as in a preview of a folder.

## Related

- [ADR 0016](0016-headless-browser.md), [ADR 0071](0071-the-engine-is-a-process.md)
- `cli-rs/local/src/confined.rs`, `host-rs/web/src/engine/toolbox.rs`, `packages/jarvis-host/src/jarvis_host/web/liveapp.py`
