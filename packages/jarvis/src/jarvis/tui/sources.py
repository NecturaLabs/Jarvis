"""Read snapshots for the interactive CLI. Opening a reference never reads a path or URL."""

import re
from dataclasses import dataclass, field

from rich.text import Text

from jarvis.redact import redact
from jarvis.tui.console import sanitize_terminal

_MAX_SOURCES = 64
_MAX_CHARS = 8192
_REFERENCE = re.compile(r"\[(S[0-9]{1,10})\]")


@dataclass(slots=True)
class Sources:
    """Keep bounded, redacted excerpts for one turn and never recycle an earlier turn's IDs."""

    pages: dict[str, Text] = field(default_factory=dict[str, Text], repr=False)
    _serial: int = 0

    def cite(self, label: str, page: str) -> str:
        """Return the key for a page delivered to the model."""
        if len(self.pages) >= _MAX_SOURCES or not page.strip():
            return ""
        self._serial += 1
        key = f"S{self._serial}"
        title = " ".join(sanitize_terminal(redact(label)).split())
        body = sanitize_terminal(redact(page))
        detail = Text(f"[{key}] {title}", style="jarvis.tool")
        detail.append("\nSnapshot at read time\n", style="jarvis.muted")
        detail.append(body[:_MAX_CHARS], style="not bold")
        if len(body) > _MAX_CHARS:
            detail.append("\n… excerpt shortened", style="jarvis.muted")
        self.pages[key] = detail
        return key

    def summary(self, reply: str) -> Text:
        """Resolve only this turn's keys. The label always comes from the read operation."""
        out = Text()
        keys = dict.fromkeys(_REFERENCE.findall(reply))
        missing = [key for key in keys if key not in self.pages]
        if missing:
            out.append("Unavailable references · " + ", ".join(missing[:8]), style="jarvis.warn")
        if self.pages:
            if out:
                out.append("\n")
            out.append("Read snapshots · /sources", style="jarvis.muted")
            known = [key for key in keys if key in self.pages]
            for key in (known or list(self.pages))[:4]:
                out.append("\n" + self.pages[key].plain.splitlines()[0], style="jarvis.tool")
        return out
