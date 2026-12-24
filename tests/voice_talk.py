"""Has the agent of the voice service answer requests, and prints all that its hooks were told.

`voice_sides` starts it in a home of its own. The file it is given holds the requests as JSON.
"""

import gc
import json
import queue
import sys
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from jarvis import __version__, config, paths, profiles
from jarvis.audit import AuditLog
from jarvis.hooks import Hooks, Steer
from jarvis.model import ModelError
from jarvis.operations import Registry
from jarvis.pictures import Picture
from jarvis.policy import Origin
from jarvis.secretfile import write_private_json
from jarvis.shortcuts import Reach
from jarvis_host import modes, toolprogram
from jarvis_host.media import download
from jarvis_host.pc.processes import process_ops
from jarvis_host.pc.watch import ScreenWatch
from jarvis_host.pc.windows import window_ops
from jarvis_host.services import reads_pictures
from jarvis_host.voiceagent import Service, VoiceAgent
from jarvis_host.voices import VoiceControl
from jarvis_host.voicesetup import VOICE_VIA


class Voice:
    """The hooks of one request: they keep what they are told, and may stop it at a point."""

    def __init__(self, asked: dict[str, Any]) -> None:
        """`asked` may say `stops_at`, a thing told whose number ends the request, and `heard`.

        With `makes_out`, seconds and whether they were a stop, words are said there that have to be
        made out first. `over` holds words that are said over the request: `at` a thing told and its
        number, their `text`, and with it what else a `Steer` has. `whose` is what `handle` is told
        of whose request it is; with `granted`, the owner let those heard in PC audio act for them.
        """
        super().__init__()
        self.asked = asked
        self.told: list[list[object]] = []
        self.stopped = threading.Event()
        self.waiting: list[Steer] = []
        self.until = 0.0  # when the words that are made out are known

    def note(self, what: str, *about: object) -> None:
        """Keep something, and end the request when it was to end there."""
        self.told.append([what, *about])
        for over in self.asked.get("over", ()):
            if over["at"] == [what, sum(row[0] == what for row in self.told)]:
                said: dict[str, Any] = {name: over[name] for name in over if name != "at"}
                said["origin"] = Origin(said.get("origin", "owner_speech"))
                self.waiting.append(Steer(**said))
        name, count = self.asked.get("stops_at", ["", 0])
        if name == what and sum(row[0] == what for row in self.told) >= count:
            seconds, is_stop = self.asked.get("makes_out", [0, True])
            self.until = time.monotonic() + seconds
            if is_stop:
                self.stopped.set()

    def cancelled(self) -> bool:
        """Whether the request is to end, once that is known."""
        time.sleep(max(0.0, self.until - time.monotonic()))
        return self.stopped.is_set()

    def steer(self) -> list[Steer]:
        """Give the words that were said over the request, once."""
        taken, self.waiting = self.waiting, []
        return taken

    def until_heard(self) -> bool:
        """Whether words were said over the answer while it was heard."""
        self.note("until heard?")
        return bool(self.waiting)

    def heard(self) -> str | None:
        """What of the reply was heard."""
        self.note("heard?")
        return self.asked.get("heard")

    def narrate(self, line: str) -> bool:
        """Say the model's own line."""
        self.note("narrate", line)
        return bool(self.asked.get("narrates"))

    def recorded(self, row: dict[str, object]) -> None:
        """Keep the name of a line of the audit log: the log itself is compared by its file."""
        self.note("row", row.get("event"), row.get("op"), row.get("via"))

    def hooks(self) -> Hooks:
        """Those of a voice."""
        return Hooks(
            recorded=self.recorded,
            waking=lambda: self.note("waking"),
            still_waiting=lambda: self.note("still_waiting"),
            cancelled=self.cancelled,
            speak=lambda text: self.note("say", text),
            play=lambda _sound: self.note("play"),
            hushed=self.stopped.is_set,
            making_sound=nullcontext,
            hush=lambda: self.note("hush"),
            quiet=lambda: self.note("quiet"),
            input_recording=self.asked.get("recording", ""),
            finished=lambda outcome: self.note("finished", outcome),
            heard_reply=self.heard,
            steer=self.steer,
            steering=lambda: bool(self.waiting),
            until_heard=self.until_heard,
            answering=lambda: self.note("answering"),
            started_slow=lambda op: self.note("slow", op),
            narrate=self.narrate,
            pc_echo=self.asked.get("echo", ""),
            pc_overlap=self.asked.get("overlap"),
            pc_wake_gap_s=self.asked.get("wake_gap_s"),
            commands=Reach(self.asked.get("commands", "none")),
            session=lambda name: self.note("session", bool(name)),
        )


def _changes(file: Path, change: dict[str, Any] | str | None) -> None:
    """Have somebody else change some fields of the conversation's file, or all, or delete it."""
    if change is None:
        file.unlink()
        return
    if isinstance(change, dict):
        read = json.loads(file.read_text(encoding="utf-8"))
        if "older_s" in change:
            read["saved_at"] -= change["older_s"]
        change = json.dumps({**read, **change})
    file.write_text(change, encoding="utf-8")


def _looks(agent: VoiceAgent, condition: str) -> object:
    """Ask about a picture as a watch does. Return whether it shows that, or that nobody knows."""
    if not agent.sees():
        return "sees nothing"
    try:
        return agent.glance(Picture("watch.png", "image/png", b"\x89PNG", 1, 1), condition)
    except ModelError:
        return "nobody knows"


def _chooses(asked: dict[str, Any]) -> None:
    """Have somebody else choose the mode, one used so many seconds ago, and the profile."""
    if "profile" in asked:
        paths.profile_file().write_text(f"{asked['profile']}\n", encoding="utf-8")
    if "mode" in asked:
        mode, _, ago = asked["mode"].partition(" ")
        used = time.time() - float(ago or 0)
        write_private_json(modes.state_file(), {"version": 1, "mode": mode, "used": used})


def main() -> None:
    """Answer the requests of the file that is named, one after the other."""
    paths.select_app(paths.HOST_APP)
    profiles.start_process()
    asks = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))

    voice = Voice({})
    control = VoiceControl(config.load().audio.voice)
    hears_pc = config.load().audio.listen_to_pc

    def begun() -> VoiceAgent:
        """Put it together as the voice service does, with the watches as its only own tools."""
        cfg = config.load()
        audit = AuditLog(paths.audit_file(), tags={"via": VOICE_VIA}, privacy=cfg.privacy)
        watch = ScreenWatch(window_ops(cfg.tools), process_ops(cfg.tools), audit=audit)
        has = {"authority": True, "recalls_s": 0, "records": True, "speaks": True, "watches": True}
        about = {
            "python": sys.executable,
            "version": __version__,
            "sandbox": paths.profile() == paths.SANDBOX,
            "voice": has,
        }
        service = Service(
            about,
            lambda: Registry(watch.operations()),
            # What the owner lets those heard in PC audio do is known to the service alone.
            lambda _at: bool(voice.asked.get("granted")),
            lambda: {"voice": control.setting(), "hears_pc": hears_pc},
            lambda: reads_pictures(modes.effective(cfg, modes.current())),
            download.downloads(cfg.tools).tell,
        )
        agent = VoiceAgent(toolprogram.chosen(cfg.tools), audit, service)
        watch.attach(agent)
        return agent

    ends: queue.SimpleQueue[str] = queue.SimpleQueue()
    download.downloads(config.load().tools).speak_with(ends.put)
    agent = begun()
    came: list[dict[str, object]] = []
    for asked in asks:
        _chooses(asked)
        if "voice" in asked:
            control.reload(lambda _before, voice=asked["voice"]: voice)
        hears_pc = asked.get("hears_pc", hears_pc)
        if "reads" in asked:
            came.append({"reads": getattr(agent, asked["reads"])()})
            continue
        if "looks_for" in asked:
            came.append({"seen": _looks(agent, asked["looks_for"])})
            continue
        if "file" in asked:
            _changes(paths.conversation_file(), asked["file"])
        if asked.get("restarts"):
            del agent  # which ends its program
            gc.collect()
            agent = begun()
        voice = Voice(asked)
        began = time.monotonic()
        whose: dict[str, Any] = {"origin": "owner_speech", **asked.get("whose", {})}
        whose["origin"] = Origin(whose["origin"])
        reply = agent.handle(asked["words"], voice.hooks(), **whose)
        took = time.monotonic() - began
        came.append({"reply": reply, "told": voice.told, "took": took})
        if asked.get("downloads"):
            came.append({"downloaded": ends.get(timeout=30)})
    print(json.dumps(came))


if __name__ == "__main__":
    main()
