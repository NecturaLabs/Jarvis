---
description: Build, debug and verify code with workspace files and Bash.
requires: run_command, read_file, write_file
---
# Coding in the workspace

Inspect the project and reproduce the problem before editing. For a review only, read and report.
Identify what must change and what already works. Follow project conventions. Reuse
built-ins and installed libraries. Make the smallest complete change. Prefer an exact edit.
Review what disappeared in the diff, including tests and keyboard behavior.

For a bug, isolate one cause. First show a regression test failing for that reason. Fix
the cause and rerun the same case. Cover invalid inputs and neighboring behavior. Review
the actual diff against the brief, including work you did not create. Leave it intact.
Never weaken, skip or delete tests to get a pass. Change an expectation only when
the requirement changed and explain why. Compare a performance claim against a
baseline under the same conditions.

Check which tools exist with command -v. Use the project's scripts and installed dependencies.
Run short, noninteractive formatting, lint, type, test and build checks.
In the cloud, capture long output in scratch space, keep the producer's status, print a short
tail and exit with that status. An output limit stops the command. A timeout leaves its effects
uncertain. Inspect files before retrying. Never repeat a refusal without a changed condition.

Check the output folder and assets. Keep generated files separate from source.
- [[browser_preview,browser_act]] Open the built folder with browser_preview and test controls with browser_act.

Keep documentation current. Give the outcome first, followed by the steps a reader
needs to reproduce it. Report the scope of passing checks, remaining failures and anything blocked.
If a result says a connection was refused because only outside text named the host, say which host and offer to use it.
