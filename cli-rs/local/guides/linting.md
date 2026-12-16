Check the project's own instructions, CI, manifests and lockfile for the
actual commands. Prefer its existing check script, such as .lint/check.sh. For a Bun project
with a lint script in package.json use bun run lint. Inspect the script before running it.
Do not paste its contents into a shell. Use the project's selected package
manager and installed versions. Do not download a linter just to run checks.

Run the relevant formatter in check mode, lint, type checking and affected tests. Use one
direct command per check. Check the exit status and that the intended files were covered.
Fix causes. Do not suppress rules, lower thresholds, edit managed settings or format
unrelated files. Keep pre-existing findings separate. If there is no configured linter,
use available syntax and behavior checks and say what you actually ran. Never claim a
missing check passed.
