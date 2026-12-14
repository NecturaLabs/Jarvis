"""Bordered multiline composer with `/` slash & `@` file autocomplete, `!cmd`, and status bar."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Final, override

from prompt_toolkit import PromptSession
from prompt_toolkit.buffer import CompletionState
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.filters import Condition, has_completions
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys

from jarvis import paths
from jarvis.client.instructions import reserved
from jarvis.tui.console import TuiConsole
from jarvis.tui.footer import StatusInfo
from jarvis.tui.frames import FrameOutput, bind_history, configure_escape
from jarvis.tui.modes import PermissionMode
from jarvis.tui.viewport import PromptViewport, input_style, parse_shell_escape

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.document import Document
    from prompt_toolkit.key_binding.key_processor import KeyPressEvent, KeyProcessor

    from jarvis.pictures import Picture

__all__ = [
    "SLASH_COMMANDS",
    "Composer",
    "PasteStore",
    "PermissionMode",
    "SlashAndFileCompleter",
    "StatusInfo",
    "list_project_files",
    "parse_shell_escape",
    "read_git_branch",
]

SLASH_COMMANDS: Final[tuple[tuple[str, str], ...]] = (
    ("/help", "Commands and keyboard shortcuts"),
    ("/config", "Open settings"),
    ("/options", "Open settings"),
    ("/clear", "Start a fresh conversation"),
    ("/resume", "Resume a saved session"),
    ("/rename", "Name this session"),
    ("/effort", "Set thinking effort (none, low, medium, high)"),
    ("/model", "Choose a model"),
    ("/usage", "Account limits and reset times"),
    ("/spotify", "Inspect, connect, or disconnect Spotify"),
    ("/wake", "Toggle VAD-gated wake-word listening (on/off)"),
    ("/trust", "List trusted project folders"),
    ("/status", "Session and connection details"),
    ("/steps", "Inspect results from the last turn"),
    ("/context", "Show context usage and conversation size"),
    ("/followups", "Set Enter while working (steer or queue)"),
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
    patterns = [fnmatch.translate(os.path.normcase(p)) for p in _load_gitignore(root)]
    ignored = re.compile("|".join(patterns)).match if patterns else None
    results: list[str] = []

    def _walk(directory: Path, relative: Path, depth: int) -> None:
        if depth > MAX_DEPTH:
            return
        try:
            entries = sorted(
                directory.iterdir(), key=lambda p: (not p.info.is_dir(), p.name.lower())
            )
        except OSError:
            return
        for entry in entries:
            if len(results) >= limit:
                return
            name = entry.name
            path = relative / name
            if name in _SKIP_DIRS or entry.is_symlink() or reserved(path):
                continue
            rel = path.as_posix()
            if ignored and (ignored(os.path.normcase(rel)) or ignored(os.path.normcase(name))):
                continue
            if entry.is_dir():
                _walk(entry, path, depth + 1)
            elif entry.is_file():
                results.append(rel)

    _walk(root, Path(), 0)
    return results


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


class _DraftHistory(FileHistory):
    """Recall expanded pastes in this editor without saving their bodies to disk."""

    def __init__(self, path: Path, pastes: PasteStore) -> None:
        super().__init__(str(path))
        self.pastes = pastes
        self.temporary = False

    @override
    def append_string(self, string: str) -> None:
        if re.search(r"\[(?:Image|Video) #\d+", string):
            return
        expanded = self.pastes.expand(string)
        self.temporary = expanded != string
        super().append_string(expanded)

    @override
    def store_string(self, string: str) -> None:
        large = (
            len(string) > _PASTE_CHAR_THRESHOLD or len(string.splitlines()) > _PASTE_LINE_THRESHOLD
        )
        if not (self.temporary or large or _PASTE_TOKEN.search(string)):
            with contextlib.suppress(OSError):
                super().store_string(string)

    @override
    def load_history_strings(self) -> Iterable[str]:
        with contextlib.suppress(OSError, UnicodeError):
            for line in super().load_history_strings():
                if not _PASTE_TOKEN.search(line):
                    yield line


class SlashAndFileCompleter(Completer):
    """Fuzzy `/` slash command and `@` project file completer."""

    def __init__(self, folder: Path) -> None:
        """Create a completer rooted at `folder`."""
        self._folder = folder
        self._cache: list[str] | None = None
        self._cached_at = 0.0

    def _files(self) -> list[str]:
        now = time.monotonic()
        if self._cache is None or now - self._cached_at > FILE_CACHE_S:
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
            for cmd, desc in sorted(
                SLASH_COMMANDS, key=lambda pair: not pair[0].startswith(needle)
            ):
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


class Composer:
    """`prompt_toolkit` multiline composer for the inline TUI."""

    def __init__(  # ruff: ignore[too-many-parameters] - keyboard, history and output dependencies
        self,
        folder: Path,
        status: StatusInfo,
        *,
        on_cycle_mode: Callable[[], PermissionMode],
        on_ptt_toggle: Callable[[], str | None] | None = None,
        history_file: Path | None = None,
        console: TuiConsole | None = None,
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
        with contextlib.suppress(OSError):
            hist_path.parent.mkdir(parents=True, exist_ok=True)
        history = _DraftHistory(hist_path, self.pastes)

        self._session: PromptSession[str] = PromptSession(
            history=history,
            completer=SlashAndFileCompleter(folder),
            complete_while_typing=Condition(
                lambda: not self._session.default_buffer.text.startswith("/")
            ),
            multiline=True,
            mouse_support=bool(console and console.frames),
            key_bindings=self._build_bindings(),
            style=input_style(),
            reserve_space_for_menu=0,
            prompt_continuation="  ",
        )

        app = self._session.app
        configure_escape(app)
        chord_timeout = app.timeoutlen

        def escape_delay(keys: KeyProcessor) -> None:
            # Esc dismisses suggestions but can also start Alt+Enter. Leave
            # other editor chords on their normal timeout.
            dismiss = (
                keys.key_buffer and keys.key_buffer[0].key == Keys.Escape and has_completions()
            )
            app.timeoutlen = app.ttimeoutlen if dismiss else chord_timeout

        if not os.environ.get("SSH_TTY"):
            app.key_processor.after_key_press += escape_delay
        self.viewport = PromptViewport(self._session, self.status, console or TuiConsole())
        self._session.placeholder = self.viewport.placeholder
        self.viewport.attach()
        buf = self._session.default_buffer
        buf.on_text_changed += self.status.media.discard_removed
        buf.on_text_changed += self._editing
        buf.on_cursor_position_changed += self._slash_choices

    @staticmethod
    def _slash_choices(buf: Buffer) -> None:
        # prompt-toolkit drops a sole exact match, and only recomputes on insertion.
        # The fixed slash list must also be there on deletion and before a fast Enter.
        text = buf.text
        if not text.startswith("/") or len(text.split()) != 1 or any(c.isspace() for c in text):
            return
        if buf.cursor_position != len(text):
            return
        items = list(buf.completer.get_completions(buf.document, CompleteEvent()))
        buf.complete_state = CompletionState(buf.document, items) if items else None
        buf.on_completions_changed.fire()

    def _editing(self, buf: Buffer) -> None:
        self._slash_choices(buf)
        self._last_ctrl_c = 0.0
        self.status.ctrl_c_hint = False
        self.status.notice = ""

    def _interrupt(self, event: KeyPressEvent) -> None:
        buf = event.current_buffer
        if buf.text:
            buf.reset()
            self.pastes.clear()
            self.status.media.items.clear()
            self.status.ctrl_c_hint = False
            event.app.invalidate()
            return
        now = time.monotonic()
        if now - self._last_ctrl_c <= EXIT_WINDOW_S:
            event.app.exit(exception=EOFError())
            return
        self._last_ctrl_c = now
        self.status.ctrl_c_hint = True
        asyncio.get_running_loop().call_later(EXIT_WINDOW_S, self._expire_hint, now)
        event.app.invalidate()

    def _expire_hint(self, started: float) -> None:
        if self._last_ctrl_c == started:
            self.status.ctrl_c_hint = False
            self._session.app.invalidate()

    def _build_bindings(self) -> KeyBindings:
        kb = KeyBindings()

        _bind_suggestions(kb)
        _bind_submission(kb, self.status, self.pastes)
        bind_history(kb)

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
        @kb.add("c-v")
        def _paste(event: KeyPressEvent) -> None:
            text = event.data if event.key_sequence[-1].key == Keys.BracketedPaste else None
            self.status.media.paste(event.current_buffer, self.status, text, self.pastes.collapse)

        self.status.media.bind_backspace(kb)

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
        self._slash_choices(self._session.default_buffer)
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
        self.status.media.submitted = ()
        self.viewport.print_welcome()
        self.status.ctrl_c_hint = False
        self._last_ctrl_c = 0.0
        raw = ""
        try:
            raw = self._session.prompt(
                FormattedText([("class:prompt", "\u276f ")]), default=prefill, pre_run=self._listen
            )
        except EOFError:
            return None
        except KeyboardInterrupt:
            return ""
        if isinstance(output := self._session.app.output, FrameOutput):
            output.offset = 0
        self.viewport.commit_input(raw)
        expanded = self.pastes.expand(raw)
        self.pastes.clear()
        self.status.media.items.clear()
        return expanded

    def take_pictures(self) -> tuple[Picture, ...]:
        """Transfer submitted images to one typed turn."""
        media = self.status.media
        images, media.submitted = media.submitted, ()
        return images


def _bind_suggestions(kb: KeyBindings) -> None:
    @kb.add("down", filter=has_completions)
    def _next(event: KeyPressEvent) -> None:
        buf = event.current_buffer
        state = buf.complete_state
        if state and buf.text.startswith("/"):
            state.complete_index = ((state.complete_index or 0) + 1) % len(state.completions)
            return
        if state and state.complete_index is None:
            buf.complete_next()
        buf.complete_next()

    @kb.add("up", filter=has_completions)
    def _previous(event: KeyPressEvent) -> None:
        buf = event.current_buffer
        state = buf.complete_state
        if state and buf.text.startswith("/"):
            state.complete_index = ((state.complete_index or 0) - 1) % len(state.completions)
            return
        buf.complete_previous()

    @kb.add("tab", filter=has_completions)
    def _accept(event: KeyPressEvent) -> None:
        buf = event.current_buffer
        if (state := buf.complete_state) and state.completions:
            buf.apply_completion(state.current_completion or state.completions[0])
            buf.insert_text(" ")

    @kb.add("escape", filter=has_completions)
    def _dismiss(event: KeyPressEvent) -> None:
        event.current_buffer.cancel_completion()


def _bind_submission(kb: KeyBindings, status: StatusInfo, pastes: PasteStore) -> None:
    @kb.add("enter")
    def _submit(event: KeyPressEvent) -> None:
        buf = event.current_buffer
        if buf.document.text_before_cursor.endswith("\\"):
            buf.delete_before_cursor(1)
            buf.insert_text("\n")
            return
        if status.media.submit(event, status, pastes.expand):
            return
        matches = buf.complete_state
        if matches and matches.completions and buf.text.startswith("/") and " " not in buf.text:
            # Selecting a row does not replace the query until it is accepted.
            buf.text = (matches.current_completion or matches.completions[0]).text
        elif matches and matches.completions:
            buf.apply_completion(matches.current_completion or matches.completions[0])
        buf.validate_and_handle()
