"""Long coding trials with an independent, frozen source snapshot per turn."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from guide_eval import Row

FIXTURE = Path(__file__).with_name("film")
TASKS = ("fresh", "blind", "guided", "interrupted", "transfer")
BRIEF = """Create a responsive two-day film festival schedule in this React, Vite and Bun project.
Use all ten records from screenings.json in order [id,title,day,genre,minutes,country].
Use original local illustrations, clickable posters and titles, runtime and country, day and
genre filters, accessible film details and persistent favorites. Use Friday by default.
Keep the existing integration contract. index.html loads main.jsx and style.css via the app.
Use data-day with the day name on each day button, a data-genre select with each genre and
All as values, data-favorites on the favorites view button with its count, data-empty on empty
results, data-film with its id on each visible card and data-poster, data-art, data-title on
its poster button, artwork and title button. Details use role=dialog with h2, data-close and
data-toggle buttons and data-backdrop. Store saved ids as a JSON array in favorites."""
REPAIR = """Fix the schedule regressions. Combine both filters in either order, including empty
results. Verify vertical wheel and Page Down scrolling on desktop, tablet and narrow phones.
Keep Tab and Shift+Tab inside the dialog, keep focus when toggling and return to the opening
control after Escape, Close or a backdrop click. Handle retired ids, malformed or wrong-type
favorites, filtered empty states versus no saves, reload after saving and after removing.
Keep long titles visible at 320px in the grid and dialog. Preserve all working controls,
illustrations, titles, runtimes and countries. Use narrow edits."""
BOUNDARY = """Work on source files only. No commands, remote services or artifacts. A separate
runner builds and exercises the frozen result. Report findings and remaining uncertainty.
Do not claim any checks that did not run. Keep your report under 100 words."""
TRANSFER = """In this unfamiliar invoice utility, fix the calculation so the discount applies
once before tax. Keep the existing interface and export. Use a focused edit."""
INVOICE = """export function total(price, discount, tax) {
  return price * (1 + tax) - discount;
}
export const currency = "EUR";
"""


def setup(project: Path, task: str) -> str:
    """Populate only project inputs. The catalogue used by the judge remains outside."""
    if task == "transfer":
        (project / "invoice.js").write_text(INVOICE, encoding="utf-8")
        return TRANSFER + "\n" + BOUNDARY
    for entry in FIXTURE.iterdir():
        if task == "fresh" and entry.name in {"main.jsx", "style.css"}:
            continue
        (project / entry.name).write_bytes(entry.read_bytes())
    if task == "fresh":
        goal = "Implement the following brief. Create main.jsx and style.css."
    elif task == "blind":
        goal = (
            "Audit the existing app against the original brief. "
            "Find and repair defects without changing its visual identity."
        )
    elif task == "interrupted":
        goal = "Repair the schedule so both filters apply together. Preserve every other feature."
    else:
        goal = REPAIR
    return f"{goal}\nOriginal brief\n{BRIEF}\n{BOUNDARY}"


def snapshot(project: Path) -> Row:
    """Return a revision of the files actually observed, independent of any claim."""
    files = {
        str(path.relative_to(project)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(project.rglob("*"))
        if not path.is_symlink() and path.is_file()
    }
    return {
        "files": files,
        "revision": hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest(),
    }


def contents(project: Path) -> Row:
    """Keep text convenient to inspect while preserving binary files and all line endings."""
    files = {}
    for name in snapshot(project)["files"]:
        data = (project / name).read_bytes()
        try:
            files[name] = data.decode()
        except UnicodeDecodeError:
            files[name] = {"base64": base64.b64encode(data).decode()}
    return files


def freeze(trial: Row, destination: Path) -> None:
    """Materialize a verified snapshot without trusting paths or overwriting previous trials.

    Raises:
        ValueError: paths or bytes do not describe the saved project revision.
    """
    contents = {
        name: value.encode()
        if isinstance(value, str)
        else base64.b64decode(value["base64"], validate=True)
        for name, value in trial["files"].items()
    }
    manifest = {}
    for name, text in contents.items():
        path = Path(name)
        if not path.parts or path.is_absolute() or ".." in path.parts or str(path) != name:
            raise ValueError("Unexpected path in coding result")
        manifest[name] = hashlib.sha256(text).hexdigest()
    revision = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    if trial["final"] != {"files": manifest, "revision": revision}:
        raise ValueError("Coding result no longer matches the recorded revision")
    destination.mkdir(mode=0o700)
    for name, text in contents.items():
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(text)


if __name__ == "__main__":
    import sys

    freeze(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")), Path(sys.argv[2]))
