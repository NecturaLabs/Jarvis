"""Local Silero VAD v6 runner and burst gate for `jarvis` voice client (ADR 0062).

Uses the public MIT `silero_vad.onnx` fetched once from `/gateway/v1/vad/model` and verified
against its pinned SHA-256 digest. Silence stays on the user's computer; only speech bursts
(with benchmark-verified 0.8 s pre-roll and 1.0 s hangover) leave the machine.
"""

from __future__ import annotations

import collections
import hashlib
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from jarvis import files, paths
from jarvis.client.client import GatewayError, TokenSession, _extract_error
from jarvis.voice_client import VoiceClientError
from jarvis.voice_client.packages import prepare

if TYPE_CHECKING:
    from pathlib import Path

    import numpy as np
    from numpy.typing import NDArray

RATE: Final = 16_000
VAD_CHUNK: Final = 512  # 32 ms at 16 kHz
VAD_CONTEXT: Final = 64
SILERO_VAD_SHA256: Final = "1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3"


@dataclass(frozen=True, slots=True)
class VadParams:
    """Verified Silero VAD gating parameters from offline wake simulation."""

    thresh: float = 0.25
    neg_thresh: float = 0.125
    pre_roll_s: float = 0.8
    hangover_s: float = 1.0


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_vad_model(session: TokenSession, cache_path: Path | None = None) -> Path:
    """Return the cached local `silero_vad.onnx` path, fetching and verifying it if missing.

    Raises:
        VoiceClientError: download failed or the downloaded file failed SHA-256 verification.
    """
    target = cache_path or paths.vad_cache_file()
    if target.is_file() and _sha256_file(target) == SILERO_VAD_SHA256:
        return target
    try:
        resp = session.request("GET", "/gateway/v1/vad/model", timeout=60.0)
    except GatewayError as exc:
        msg = f"Could not download Silero VAD model: {exc}"
        raise VoiceClientError(msg) from exc
    if resp.is_error:
        _, message = _extract_error(resp)
        msg = f"Could not download Silero VAD model: {message}"
        raise VoiceClientError(msg)
    raw = resp.content
    actual = hashlib.sha256(raw).hexdigest()
    if actual != SILERO_VAD_SHA256:
        msg = "Silero VAD model failed SHA-256 verification."
        raise VoiceClientError(msg)
    files.write_atomic_bytes(target, raw, mode=0o644)
    return target


class SileroVad:
    """Silero VAD v6 ONNX runner over 512-sample (32 ms) 16 kHz mono chunks."""

    def __init__(self, model_path: Path) -> None:
        """Load the Silero VAD ONNX model on one CPU thread.

        Raises:
            VoiceClientError: the platform cannot run the optional wake packages.
        """
        prepare("wake")
        try:
            import numpy as np  # ruff: ignore[import-outside-top-level] - optional wake package
            import onnxruntime as ort  # ruff: ignore[import-outside-top-level] - optional wake package
        except (ImportError, OSError) as exc:
            msg = f"Wake detection needs ONNX Runtime on a supported platform. {exc}"
            raise VoiceClientError(msg) from exc

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        opts.log_severity_level = 3
        self._session = ort.InferenceSession(
            str(model_path), sess_options=opts, providers=["CPUExecutionProvider"]
        )
        self.reset()
        self._sr = np.array(RATE, dtype=np.int64)

    def reset(self) -> None:
        """Reset recurrent state and context window."""
        import numpy as np  # ruff: ignore[import-outside-top-level] - only wake listening needs arrays

        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, VAD_CONTEXT), dtype=np.float32)

    def probability(self, chunk: NDArray[np.int16]) -> float:
        """Return speech probability (0.0..1.0) for one 512-sample int16 chunk."""
        import numpy as np  # ruff: ignore[import-outside-top-level] - only wake listening needs arrays

        floats = chunk.astype(np.float32) / 32768.0
        x = np.concatenate([self._context, floats.reshape(1, -1)], axis=1)
        out, self._state = self._session.run(
            None, {"input": x, "state": self._state, "sr": self._sr}
        )
        self._context = x[:, -VAD_CONTEXT:]
        return float(np.asarray(out).reshape(-1)[0])


class VadBurstGate:
    """Ring-buffer + hysteresis burst emitter: silence never leaves the computer."""

    def __init__(self, params: VadParams | None = None) -> None:
        """Create a burst gate tuned to `params`."""
        self.params = params or VadParams()
        self._pre_roll_chunks = max(1, math.ceil(self.params.pre_roll_s * RATE / VAD_CHUNK))
        self._hangover_chunks = max(1, math.ceil(self.params.hangover_s * RATE / VAD_CHUNK))
        self._pre_roll: collections.deque[bytes] = collections.deque(maxlen=self._pre_roll_chunks)
        self._active = False
        self._silent = 0

    @property
    def active(self) -> bool:
        """Whether a speech burst is currently open."""
        return self._active

    def reset(self) -> None:
        """Clear pre-roll ring buffer and close any open burst."""
        self._pre_roll.clear()
        self._active = False
        self._silent = 0

    def feed(self, pcm: bytes, prob: float) -> list[tuple[str, bytes]]:
        """Process one 512-sample PCM chunk with its VAD probability; return burst events."""
        events: list[tuple[str, bytes]] = []
        if not self._active:
            self._pre_roll.append(pcm)
            if prob >= self.params.thresh:
                self._active = True
                self._silent = 0
                events.append(("burst_start", b""))
                while self._pre_roll:
                    events.append(("audio", self._pre_roll.popleft()))
            return events

        events.append(("audio", pcm))
        if prob >= self.params.neg_thresh:
            self._silent = 0
        else:
            self._silent += 1
            if self._silent >= self._hangover_chunks:
                self._active = False
                self._silent = 0
                events.append(("burst_end", b""))
        return events
