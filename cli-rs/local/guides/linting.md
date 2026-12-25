Check the project's own instructions, CI, manifests and lockfile for
the actual commands. Prefer its existing check script, such as .lint/check.sh. For a Bun project
with a lint script in package.json use bun run lint. Inspect the script before running it. Do not
paste its contents into a shell. Use the project's selected package manager and installed
versions.

A project you start has linting from its first files, before the features. Use the public
NecturaLabs standard. It needs git, bash and Python 3.11 or newer. Clone it into a new folder
under TMPDIR, then install the bundle for the language into the project:
git clone --depth 1 https://github.com/NecturaLabs/lint-standards "$TMPDIR/lint-standards"
python3 "$TMPDIR/lint-standards/lint.py" install typescript --target .
Bundles: typescript (also JavaScript, JSX, CSS and JSON), eslint (added for Svelte or Astro),
python, rust, unity, unreal. Run the scaffolder first and remove its demo files. Pin the tools as
development packages: @biomejs/biome and typescript, or ruff and ty. Name bash .lint/check.sh as
the lint command in place of a linter the scaffolder brought. Never edit managed files under .lint
and do not read them: they are long rule lists, and the linter names each rule it finds broken.

For TypeScript delete the scaffolder's tsconfig files before you install. A tsconfig.json that only
lists references makes the type check pass without reading any code. In the new one set types, such
as vite/client, set noEmit to true and include src and the build config. Use tsc --noEmit in the
build script instead of tsc -b. Then plant one type error, see the check fail and remove it.

For plain JavaScript set allowJs to true and checkJs to false. The strict type rules are made for
TypeScript and report nearly every line of untyped code. Say that types were not checked. Never add
type comments or null checks only to please them.

If the standard does not cover the language or cannot run on this PC, set up the usual strict
formatter and linter of that language and say so. For a single script, run the linter on it
without installing anything into the folder. If an existing project of the user has no linter,
check your files with one that is on the computer, in one command. Do not install one or look for
more, and offer to add the standard.

Let the tools do the work. In a project you started, run the fixer on everything after each larger
step: npx biome check --write --unsafe --reporter=github . or ruff check --fix with ruff format.
It fixes most findings and prints the rest one per line. In the user's project use safe fixes, on
your own files only. Then read the lines that are left, fix all of them in one step with one small
edit each, and run the fixer again. It moves lines, so never edit from what you read before it ran.

At the end run lint, type checking and affected tests, one direct command per check. Check the exit
status and that the intended files were covered. From .lint/check.sh, exit 1 is a failure and exit
3 means a tool is missing: name that check as not run. Fix causes. Do not suppress rules, lower
thresholds, edit managed settings or format unrelated files. Keep pre-existing findings separate.
Never claim a missing check passed.
