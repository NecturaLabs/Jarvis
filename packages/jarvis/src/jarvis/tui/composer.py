"""Bordered multiline composer with `/` slash & `@` file autocomplete, `!cmd`, and status bar."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, override

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.filters import Always
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.history import FileHistory, InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth

from jarvis import paths
from jarvis.tui.console import no_color_enabled, sanitize_terminal
from jarvis.tui.modes import PermissionMode

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.document import Document
    from prompt_toolkit.key_binding.key_processor import KeyPressEvent

SLASH_COMMANDS: Final[tuple[tuple[str, str], ...]] = (
    ("/help", "Show keybindings and slash commands"),
    ("/clear", "Start a fresh conversation"),
    ("/resume", "Resume a saved session"),
    ("/effort", "Set thinking effort (none, low, medium, high)"),
    ("/model", "Show served remote model (read-only)"),
    ("/usage", "Show account tier, token & transfer usage"),
    ("/spotify", "Inspect, connect, or disconnect Spotify"),
    ("/wake", "Toggle VAD-gated wake-word listening (on/off)"),
    ("/trust", "List trusted project folders"),
    ("/status", "Show session, gateway, and voice status"),
    ("/exit", "Exit Jarvis"),
)

_SKIP_DIRS: Final = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
    }
)
_PASTE_LINE_THRESHOLD: Final = 5
_PASTE_CHAR_THRESHOLD: Final = 500
_PASTE_TOKEN: Final = re.compile(r"\[Pasted text #(\d+) \+\d+ lines\]")


MAX_DEPTH = 6
FILE_CACHE_S = 5.0
EXIT_WINDOW_S = 2.0


def read_git_branch(folder: Path) -> str:
    """Read the current git branch or short commit hash from `.git/HEAD` without subprocess."""
    current = folder.resolve()
    for candidate in (current, *current.parents):
        dot_git = candidate / ".git"
        git_dir: Path | None = None
        if dot_git.is_dir():
            git_dir = dot_git
        elif dot_git.is_file():
            try:
                line = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                return ""
            if line.startswith("gitdir:"):
                raw = line.removeprefix("gitdir:").strip()
                git_dir = Path(raw) if Path(raw).is_absolute() else (candidate / raw)
        if git_dir is None:
            continue
        head = git_dir / "HEAD"
        try:
            text = head.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            return ""
        if text.startswith("ref: refs/heads/"):
            return text.removeprefix("ref: refs/heads/")
        if text.startswith("ref: "):
            return text.removeprefix("ref: ")
        return text[:7]
    return ""


def _load_gitignore(folder: Path) -> list[str]:
    ignore_file = folder / ".gitignore"
    if not ignore_file.is_file():
        return []
    patterns: list[str] = []
    try:
        for raw in ignore_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith(("#", "!")):
                continue
            patterns.append(line.rstrip("/"))
    except OSError:
        return []
    return patterns


def list_project_files(folder: Path, *, limit: int = 500) -> list[str]:
    """List project files outside ignored and build directories."""
    root = folder.resolve()
    patterns = _load_gitignore(root)
    results: list[str] = []

    def _walk(directory: Path, depth: int) -> None:
        if depth > MAX_DEPTH:
            return
        try:
            entries = sorted(directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError:
            return
        for entry in entries:
            if len(results) >= limit:
                return
            name = entry.name
            if name in _SKIP_DIRS or entry.is_symlink():
                continue
            rel = entry.relative_to(root).as_posix()
            if any(fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(name, p) for p in patterns):
                continue
            if entry.is_dir():
                _walk(entry, depth + 1)
            elif entry.is_file():
                results.append(rel)

    _walk(root, 0)
    return results


def parse_shell_escape(text: str) -> str | None:
    """Return the command when `text` starts with `!` (inline shell escape), else None."""
    stripped = text.strip()
    if stripped.startswith("!") and len(stripped) > 1:
        return stripped[1:].strip()
    return None


class PasteStore:
    """Collapses large pasted blocks into `[Pasted text #N +M lines]` and expands on submit."""

    def __init__(self) -> None:
        """Initialize an empty paste store."""
        self._items: dict[int, str] = {}
        self._next = 1

    def collapse(self, text: str) -> str:
        """Collapse `text` if it exceeds the paste threshold; otherwise return `text` as-is."""
        lines = text.splitlines()
        if len(lines) <= _PASTE_LINE_THRESHOLD and len(text) <= _PASTE_CHAR_THRESHOLD:
            return text
        idx = self._next
        self._next += 1
        self._items[idx] = text
        return f"[Pasted text #{idx} +{len(lines)} lines]"

    def expand(self, text: str) -> str:
        """Replace collapsed paste placeholders back with their full pasted text."""
        if not self._items:
            return text

        def _repl(match: re.Match[str]) -> str:
            idx = int(match.group(1))
            return self._items.get(idx, match.group(0))

        return _PASTE_TOKEN.sub(_repl, text)

    def clear(self) -> None:
        """Forget stored pastes after a turn is submitted."""
        self._items.clear()


class SlashAndFileCompleter(Completer):
    """Fuzzy `/` slash command and `@` project file completer."""

    def __init__(self, folder: Path) -> None:
        """Create a completer rooted at `folder`."""
        self._folder = folder
        self._cache: list[str] = []
        self._cached_at = 0.0

    def _files(self) -> list[str]:
        now = time.monotonic()
        if not self._cache or now - self._cached_at > FILE_CACHE_S:
            self._cache = list_project_files(self._folder)
            self._cached_at = now
        return self._cache

    @override
    def get_completions(
        self, document: Document, complete_event: CompleteEvent
    ) -> Iterable[Completion]:
        """Yield matching `/` slash commands or `@file` references."""
        del complete_event
        before = document.text_before_cursor
        if before.startswith("/") and " " not in before:
            needle = before.lower()
            for cmd, desc in SLASH_COMMANDS:
                if cmd.startswith(needle) or needle[1:] in cmd:
                    yield Completion(cmd, start_position=-len(before), display_meta=desc)
            return

        at_idx = before.rfind("@")
        if at_idx >= 0 and (at_idx == 0 or before[at_idx - 1].isspace()):
            query = before[at_idx + 1 :]
            if " " in query:
                return
            low = query.lower()
            count = 0
            for rel in self._files():
                if not low or low in rel.lower():
                    yield Completion(f"@{rel}", start_position=-(len(query) + 1))
                    count += 1
                    if count >= 25:  # ruff: ignore[magic-value-comparison] - completion menu cap
                        break


@dataclass(slots=True)
class StatusInfo:
    """Live values shown in the composer's single-line bottom toolbar."""

    cwd: str
    branch: str = ""
    model: str = "remote"
    effort: str = "low"
    context_pct: int | None = None
    mode: PermissionMode = PermissionMode.ASK
    spotify_linked: bool | None = None
    voice_state: str = "off"
    ptt_recording: bool = False
    ptt_key: str = "c-g"
    ctrl_c_hint: bool = False

    def toolbar_text(self, width: int = 100) -> FormattedText:
        """Keep active input and permission indicators visible before optional details."""
        right = self._indicators()
        available = max(0, width - 2)
        right = [(style, text) for style, text in right if text]
        while len(right) > 1 and get_cwidth(" · ".join(t for _, t in right)) > available:
            right.pop()
        if get_cwidth(right[0][1]) > available:
            right[0] = (right[0][0], right[0][1][:available])
        room = available - get_cwidth(" · ".join(t for _, t in right))
        location = sanitize_terminal(self.cwd + (f" ({self.branch})" if self.branch else ""))
        if get_cwidth(location) + 2 > room:
            location = sanitize_terminal(self.cwd.rsplit("/", 1)[-1])
        if get_cwidth(location) + 2 > room:
            location = ""
        parts = [("class:toolbar.dim", " " + location + " " * (room - get_cwidth(location)))]
        for index, part in enumerate(right):
            if index:
                parts.append(("class:toolbar.dim", " · "))
            parts.append(part)
        return FormattedText(parts)

    def _indicators(self) -> list[tuple[str, str]]:
        parts: list[tuple[str, str]] = []
        if self.ctrl_c_hint:
            parts.append(("class:toolbar.warn", "Press Ctrl+C again to exit"))
        if self.ptt_recording:
            parts.append(("class:toolbar.rec", f"● REC ({self.ptt_key} stop)"))
        elif self.voice_state != "off":
            parts.append(("class:toolbar.rec", f"● MIC:{self.voice_state}"))
        parts.extend([("class:toolbar.mode", self.mode.label), ("class:toolbar.dim", self.effort)])
        if self.context_pct is not None:
            parts.append(("class:toolbar.dim", f"ctx:{self.context_pct}%"))
        if self.spotify_linked:
            parts.append(("class:toolbar.ok", "Spotify"))
        return parts


_INPUT_STYLE = Style.from_dict(
    {
        "bottom-toolbar": "noreverse",
        "toolbar.dim": "dim",
        "toolbar.rec": "ansired bold",
        "toolbar.warn": "ansiyellow",
        "toolbar.ok": "ansigreen",
        "toolbar.mode": "ansicyan",
        "prompt": "bold",
        "rule": "ansibrightblack",
    }
)


class Composer:
    """`prompt_toolkit` bordered multiline composer for the inline TUI."""

    def __init__(
        self,
        folder: Path,
        status: StatusInfo,
        *,
        on_cycle_mode: Callable[[], PermissionMode],
        on_ptt_toggle: Callable[[], str | None] | None = None,
        history_file: Path | None = None,
    ) -> None:
        """Initialize the composer with keybindings, completer, and persistent history."""
        self.folder = folder
        self.status = status
        self.pastes = PasteStore()
        self.voice_pending: Callable[[], bool] | None = None
        self._on_cycle_mode = on_cycle_mode
        self._on_ptt_toggle = on_ptt_toggle
        self._last_ctrl_c = 0.0

        hist_path = history_file if history_file is not None else paths.tui_history_file()
        try:
            hist_path.parent.mkdir(parents=True, exist_ok=True)
            history = FileHistory(str(hist_path))
        except OSError:
            history = InMemoryHistory()

        self._session: PromptSession[str] = PromptSession(
            history=history,
            completer=SlashAndFileCompleter(folder),
            complete_while_typing=True,
            multiline=True,
            key_bindings=self._build_bindings(),
            bottom_toolbar=self._toolbar,
            style=Style.from_dict({"bottom-toolbar": "noreverse"})
            if no_color_enabled()
            else _INPUT_STYLE,
            reserve_space_for_menu=0,
            prompt_continuation="  ",
        )

        # The terminal reports all remaining rows on its first cursor-position reply.
        # Grow with the draft itself, leaving extra room only for open completions.
        window = self._session.app.layout.current_window
        window.dont_extend_height = Always()
        window.height = self._input_height

    def _input_height(self) -> Dimension:
        buffer = self._session.default_buffer
        matches = buffer.complete_state
        extra = min(5, len(matches.completions)) if matches else 0
        return Dimension(min=buffer.document.line_count + extra)

    def _toolbar(self) -> FormattedText:
        width = self._session.app.output.get_size().columns
        return FormattedText([("class:rule", "─" * width + "\n"), *self.status.toolbar_text(width)])

    def _prompt(self) -> FormattedText:
        app = self._session.app
        width = app.output.get_size().columns
        top = "" if app.is_done else "─" * width + "\n"
        return FormattedText([("class:rule", top), ("class:prompt", "\u276f ")])

    def _interrupt(self, event: KeyPressEvent) -> None:
        buf = event.current_buffer
        if buf.text:
            buf.reset()
            self.pastes.clear()
            self.status.ctrl_c_hint = False
            event.app.invalidate()
            return
        now = time.monotonic()
        if now - self._last_ctrl_c <= EXIT_WINDOW_S:
            event.app.exit(exception=EOFError())
            return
        self._last_ctrl_c = now
        self.status.ctrl_c_hint = True
        event.app.invalidate()

    def _build_bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add("enter")
        def _submit(event: KeyPressEvent) -> None:
            buf = event.current_buffer
            if buf.text.endswith("\\"):
                buf.delete_before_cursor(1)
                buf.insert_text("\n")
                return
            buf.validate_and_handle()

        @kb.add("escape", "enter")
        def _newline(event: KeyPressEvent) -> None:
            event.current_buffer.insert_text("\n")

        @kb.add("s-tab")
        def _cycle_mode(event: KeyPressEvent) -> None:
            self.status.mode = self._on_cycle_mode()
            event.app.invalidate()

        @kb.add("c-c")
        def _ctrl_c(event: KeyPressEvent) -> None:
            self._interrupt(event)

        @kb.add(Keys.BracketedPaste)
        def _paste(event: KeyPressEvent) -> None:
            collapsed = self.pastes.collapse(event.data)
            event.current_buffer.insert_text(collapsed)

        ptt_key = self.status.ptt_key or "c-g"
        if toggle := self._on_ptt_toggle:

            def _ptt(event: KeyPressEvent) -> None:
                transcript = toggle()
                if transcript:
                    buf = event.current_buffer
                    sep = " " if buf.text and not buf.text.endswith((" ", "\n")) else ""
                    buf.insert_text(sep + transcript)
                event.app.invalidate()

            with contextlib.suppress(ValueError):
                kb.add(ptt_key)(_ptt)

        return kb

    def _listen(self) -> None:
        if self.voice_pending is not None:
            self._session.app.create_background_task(self._yield_on_voice())

    async def _yield_on_voice(self) -> None:
        app = self._session.app
        while self.voice_pending is not None and not app.is_done:
            if self.voice_pending() and not app.current_buffer.text:
                app.exit(result="")
                return
            await asyncio.sleep(0.1)

    def prompt(self, *, prefill: str = "") -> str | None:
        """Read one user message (or None on EOF/exit), expanding any collapsed pastes."""
        self.status.ctrl_c_hint = False
        try:
            raw = self._session.prompt(self._prompt, default=prefill, pre_run=self._listen)
        except EOFError:
            return None
        except KeyboardInterrupt:
            return ""
        expanded = self.pastes.expand(raw)
        self.pastes.clear()
        return expanded
