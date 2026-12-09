# Probing Jarvis Web's steer, queue and stop live

How an agent checks the web chat's runs on the live service, when the owner asks for it. Everything here
runs headless and silent, and touches only what the agent made.

## Sign in for an hour

1. Add one row to `email_session` in the accounts database (`access.sqlite3` in the web chat's accounts
   state folder): the SHA-256 hex digest of a fresh `secrets.token_urlsafe(32)` (`jarvis.webchat.auth._digest`),
   the owner's principal (the `email_account` row joined to `discord_access` with `owner = 1`) and
   now + 3600. Keep the token in a scratch file.
2. Start a headless browser with the probe and the cookie:

   ```sh
   export AGENT_BROWSER_SESSION=jlive
   agent-browser --init-script tools/webchat_probe.js open "<api origin>/api/status"
   agent-browser eval 'document.cookie = "__Host-jarvis-chat=<token>; Path=/; Secure; SameSite=Lax; Max-Age=3600"'
   agent-browser open "<page origin>"
   ```

3. `tools/webchat_probe.js` wraps `fetch`: every `/api/send`, `steer`, `stop`, `run/follow`, `queue/*` and chat
   load is logged with its body, status and each stream event (`seq`, type and the fields that matter) in
   `window.__jlog`. Read it with `agent-browser eval 'JSON.stringify(window.__jlog)'`.

## Cases worth running

- Steer while the model thinks or runs a tool; steer while the answer streams (the answer must finish whole
  and the words go out next).
- Queue two messages (Ctrl+Enter), switch chats, reload: they still send, in order, with no page in view.
- Stop from the "working in" line after a reload; Stop 30 ms after Send; Esc with focus on the page body.
- Stop a reply with partial output, reload: the request, its steers and the partial reply stay, marked
  Stopped.
- With Speak replies on, queue a message and watch the profile's `runs/` folder: each run keeps its own
  `<chat>.<request>.json` and `.ndjson`.
- At 400 px wide: the composer's actions while a reply runs.

## Afterwards

Delete the test chats (the sidebar's delete, or `/api/chats/delete`), the `email_session` row by its digest
and the token file, and close the browser session. Never delete the browser's saved sign-ins.

## Traps

- The page is the hosting service's build of `dev`: a page fix is live only after the `dev` push; check that
  the live `chat.<hash>.js` name changed.
- The owner may chat at the same time in the same profile: tell requests apart by their words, not by order.
