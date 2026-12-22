"""The loaded voices, each once, whoever speaks with it."""

import collections
import threading
from typing import TYPE_CHECKING

from jarvis_host import voices
from jarvis_host.audio.speaker import load_voice, voice_files

if TYPE_CHECKING:
    from collections.abc import Callable, Hashable

    from jarvis.config import Config
    from jarvis_host.audio.speaker import Voice
    from jarvis_host.speechproc.base import Lane

# Voices and their speeds and languages kept ready. The models themselves are shared by all of an
# engine's voices and stay loaded, so what goes with a voice is its style alone.
MAX_VOICES = 16  # and as many again that the voice service uses


class VoiceBank:
    """Voices by all that decides how they sound; the one used longest ago goes first.

    What the voice service uses goes only for more of its own, never for web users' voices.
    """

    def __init__(self) -> None:
        """Hold nothing yet."""
        super().__init__()
        self._kept: collections.OrderedDict[Hashable, tuple[Voice, Callable[[], int]]] = (
            collections.OrderedDict()
        )
        self._own: set[Hashable] = set()  # of those, the ones the voice service uses
        self._lock = threading.Lock()
        # An engine's model is loaded with its first voice: two at once would load it twice.
        self._loading: collections.defaultdict[str, threading.Lock] = collections.defaultdict(
            threading.Lock
        )

    def get(
        self, cfg: Config, setting: str, speed: float, language: str = "", lane: Lane = "web"
    ) -> tuple[Voice, Callable[[], int]]:
        """Return the voice `setting` names, and what tells the rate it speaks at.

        A voice that is not there or cannot be loaded raises what its engine does: `OSError`,
        `ValueError` or `RuntimeError`.
        """
        key = _key(cfg, setting, speed, language)
        if (kept := self._used(key, lane)) is not None:
            return kept
        with self._lock:
            loading = self._loading[setting.partition(":")[0]]
        with loading:
            if (kept := self._used(key, lane)) is not None:
                return kept
            audio = cfg.audio
            loaded = load_voice(
                cfg.data_dir,
                setting,
                speed,
                phoneme_map=audio.kokoro_phoneme_map,
                language=lambda: language,
                bluetts=audio.bluetts,
                pockettts=audio.pockettts,
            )
            with self._lock:
                self._kept[key] = loaded
            self._used(key, lane)
            return loaded

    def _used(self, key: Hashable, lane: Lane) -> tuple[Voice, Callable[[], int]] | None:
        """Return the voice if it is kept, as the one `lane` used last."""
        with self._lock:
            if (kept := self._kept.get(key)) is None:
                return None
            self._kept.move_to_end(key)
            if lane == "voice":
                self._own.add(key)
            for own in (True, False):
                alike = [one for one in self._kept if (one in self._own) is own]
                for old in alike[:-MAX_VOICES]:
                    del self._kept[old]
                    self._own.discard(old)
            return kept


def _key(cfg: Config, setting: str, speed: float, language: str) -> Hashable:
    """Return all that decides how a voice sounds, a voice file made again included."""
    audio = cfg.audio
    name = setting.partition(":")[2]
    custom = None
    if setting.startswith(voices.BLUETTS):
        custom = audio.bluetts.voices.get(name)
    elif setting.startswith(voices.POCKETTTS):
        custom = audio.pockettts.voices.get(name)
    file = voice_files(cfg.data_dir, setting, bluetts=audio.bluetts, pockettts=audio.pockettts)[-1]
    try:
        info = file.stat()
        made = (info.st_mtime_ns, info.st_size)
    except OSError:
        made = (0, 0)
    settings = custom.model_dump_json() if custom is not None else ""
    return (str(file), made, setting, speed, language, audio.kokoro_phoneme_map, settings)
