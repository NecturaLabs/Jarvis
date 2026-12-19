---
name: split-module
description: How to split one of Jarvis's oversized modules (agent.py, voice.py and the like) into smaller ones without changing behaviour - one seam per commit, moves only, the old import path kept by re-export, and CODEOWNERS, the product-rule allow-lists and the architecture table updated in the same commit. Use when an issue or the owner asks to break up a module, and before moving any code between files.
---

# Split a module

A split changes where code lives and nothing else, so a reviewer can see in one glance that behaviour is the
same. A wrong split breaks imports, test patches and the security review lists silently. Work in a topic
worktree on a branch of its own. `tests/test_guards.py` holds every module to `MODULE_LINES` (1,500); the few
above it have their own ceiling in `MODULE_LINES_ABOVE`, which only falls: after a split, lower or remove the
module's line there.

1. **Find the seam.** One cohesive group of functions and types that the rest of the module reaches through a
   few names: read the module's docstring, `docs/architecture.md`'s row for it and its section in `docs/reference/`, and list the group's
   callers (`grep -rn "from jarvis.old import\|jarvis.old\." src tests tools`). Pick one seam, name the new
   module after what it owns, and write its "owns / must not do" lines (step 5) before moving anything. A seam
   that two other groups call into each other is the wrong cut: pick another.
2. **Measure before.** `uv run python tools/affected_tests.py packages/jarvis/src/jarvis/old.py`, run the listed files with
   `uv run pytest -q -m "not local" <files>`, and record the pass count. `uv run .lint/check.sh` is clean.
3. **Move, nothing else.** In one commit per seam: cut the group into a new file under `packages/jarvis-host/src/jarvis_host` unchanged (same names,
   bodies, comments and docstrings; give the new file a module docstring and its imports). No renames, no
   signature changes, no tidying, no new behaviour. Keep the public import path: the old module imports the
   names back (`from jarvis.new import Name as Name`) so `from jarvis.old import Name` still works. Check the
   move with `git diff --color-moved=dimmed-zebra`: everything moved must show as moved.
4. **Fix what a move breaks.** Tests that patch a name (`monkeypatch.setattr(old, "name", ...)`) must patch
   the module that now looks it up, or the patch silently stops working; search `tests/` for every name moved. A
   circular import means the seam is wrong, or the shared piece moves to its own small module first.
5. **Update the lists in the same commit**:
   - `.github/CODEOWNERS`: the new file gets the line its old file had, when the old one is listed;
   - `tests/test_product_rules.py` allow-lists, which are keyed by file (`pc/shell.py`): a moved allowed use
     (an import, a host, a path) is listed under the file that now holds it, with its reason;
   - `docs/architecture.md`: a module split into a package keeps one row, which names every module of the
     package (each cell at most 400 characters, the map at most 25,000 bytes: the map stays short); what each
     module owns and must not do goes in the area's `docs/reference/` page, under a heading of its own
     (`tools/check_docs.py` fails for a module the table does not name);
   - `CHANGELOG.md` only if something a user sees changed (it should not have).
6. **Measure after.** The same affected tests plus those of the new file pass with the same count.
   Run `uv run .lint/check.sh` and `uv run python tools/check_docs.py`. Commit `refactor(<area>): move <what> out of
   <old>.py`, push, and land through `merge-to-dev`. A split of a security-sensitive file (the `CODEOWNERS`
   list) also gets the `jarvis-security-reviewer` pass.

**A class too big for one file** (`ChatApp` was 2,400 lines; `Agent` and `VoiceLoop` are next) becomes a
chain of layer classes, one module each, each subclassing the one below, with the old class on top
(`chat/base.py` up to `chat/app.py`). Method bodies move unchanged, so `self.` calls still work:
- Map which method calls which (walk the class's AST for `self.<method>`) and order the groups so a layer calls
  only itself and the layers below; a small helper that upper layers share goes down to the base.
- `__init__` with all the state goes to the bottom layer. A subclass that assigns an attribute set below needs
  its type declared there (`self._reads: int = 0`).
- Textual finds `@on` handlers and `on_*` methods along the MRO, so they work in any layer; keep every handler
  of one message class in one layer. `BINDINGS`, `CSS` and `compose` stay on the top class.
- A module-level name goes to the lowest layer that uses it; a private one that crosses modules gets a public
  name in a rename commit first. The old module lists what others import from it in `__all__` (an `X as X`
  re-export fails ruff outside `__init__.py`), and a test that patches a moved name patches its new module.

Done when each seam is one commit, `git diff --color-moved` shows moves only, the old import path still works,
every list in step 5 names the new file, and the tests before and after agree. Stop at one seam if a
second is not clearly separate, and report what is left.
