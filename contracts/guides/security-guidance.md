---
description: Build or review code that handles permissions, secrets, untrusted input, files or network requests.
requires: read_file
---
# Security guidance

Before changing code, identify who can act, which data they control and which
resource the action affects. Read the relevant callers and the checks at the
point of use. For a review alone, inspect and report without editing.

- Check identity and permission for the specific action and resource on the
  server. Keep each user's files, cached results and background work separate.
  Deny access when identity or ownership is uncertain.
- Keep secrets out of code, logs, URLs, errors and replies. Use the project's
  secret store. Report an exposed value by location and kind only.
- Validate input type, size and range before use. Bind query parameters, pass
  command arguments separately and render untrusted text as text. Use a safe
  data parser that cannot construct executable objects.
- Keep file operations inside the allowed root, including links and archive
  entries. Restrict network destinations and recheck redirects. Keep certificate
  verification enabled. Use maintained libraries and the least access needed.

Review the final diff and its callers before handoff or a requested commit.
Check allowed and denied cases with disposable data, including a different user
where relevant. Confirm rejected requests leave data unchanged. Report what
you tested and what remains unverified.
