"""Export the Python client's public tools for native builds. No model or login required."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from jarvis import config
from jarvis.client import creds, runtime, trust

REMEMBER: dict[str, object] = {
    "schema": {
        "type": "function",
        "function": {
            "name": "remember",
            "description": (
                "Keep one short note for later chats, or forget one. Only for what the user said "
                "should last. What they want only for now or for this session or chat needs no "
                "note: just keep to it. Nothing is saved without this call. Current notes "
                "are in the instructions."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "note": {
                        "type": "string",
                        "description": (
                            "One sentence in the user's words. To forget, the note as listed."
                        ),
                        "minLength": 1,
                        "maxLength": 300,
                    },
                    "scope": {
                        "type": "string",
                        "description": (
                            "everywhere for the user and how to work. project for this one only."
                        ),
                        "enum": ["everywhere", "project"],
                    },
                    "action": {
                        "type": "string",
                        "description": "Default save.",
                        "enum": ["save", "forget"],
                    },
                },
                "required": ["note", "scope"],
                "additionalProperties": False,
            },
        },
    },
    "group": "core",
    "effect": True,
    "targets": None,
    "verbatim": ["note"],
}


TIME_NOW: dict[str, object] = {
    "schema": {
        "type": "function",
        "function": {
            "name": "time_now",
            "description": (
                "The current time and date, here or in a time zone. Never search the web for it. "
                "Answer with the time and day, and nothing about the zone unless asked."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "zone": {
                        "type": "string",
                        "description": (
                            "IANA name of the place's zone, such as Asia/Tokyo. Leave out for here."
                        ),
                        "pattern": "[A-Za-z0-9_+/-]{1,64}",
                        "maxLength": 64,
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    "group": "core",
    "effect": False,
    "targets": None,
    "verbatim": [],
}

WEATHER: dict[str, object] = {
    "schema": {
        "type": "function",
        "function": {
            "name": "weather",
            "description": (
                "The weather now and today in a city, with its local time. Never search the web "
                "for it. Ask for more days or hours only when the user did. Answer in one "
                "sentence: now, and today only where it differs."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "place": {
                        "type": "string",
                        "description": (
                            "A city, with its region or country when the name is common. For a "
                            "whole country use its capital and say so."
                        ),
                        "pattern": r"[^\d\n<>@/]{1,80}",
                        "minLength": 1,
                        "maxLength": 80,
                    },
                    "days": {
                        "type": "integer",
                        "description": "Days of forecast from today. Default 1.",
                        "minimum": 1,
                        "maximum": 7,
                    },
                    "hourly": {
                        "type": "boolean",
                        "description": "Add the next 24 hours, hour by hour.",
                    },
                    "units": {
                        "type": "string",
                        "description": "Default metric.",
                        "enum": ["metric", "imperial"],
                    },
                },
                "required": ["place"],
                "additionalProperties": False,
            },
        },
    },
    "group": "core",
    "effect": False,
    "targets": None,
    "verbatim": [],
}


SITE_LIST: dict[str, object] = {
    "schema": {
        "type": "function",
        "function": {
            "name": "site_list",
            "description": (
                "List the user's sites hosted on Jarvis Web: title, folder, who can open them, "
                "whether they are online, and the address."
            ),
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    "group": "sites",
    "effect": False,
    "targets": None,
    "verbatim": [],
}

SITE_CHANGE: dict[str, object] = {
    "schema": {
        "type": "function",
        "function": {
            "name": "site_change",
            "description": (
                "Publish or change one hosted site, only as the user asked. publish hosts a "
                "folder of the remote workspace that holds index.html, for the user alone. "
                "update publishes that folder's files as they are now, rollback the release "
                "before. resume puts an expired site online again. public opens it to anyone "
                "with the link. stop ends hosting and keeps the files."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "publish",
                            "update",
                            "resume",
                            "rollback",
                            "rename",
                            "private",
                            "public",
                            "stop",
                        ],
                    },
                    "site": {
                        "type": "string",
                        "description": "Its ID, folder or title. Not for publish.",
                        "minLength": 1,
                        "maxLength": 200,
                    },
                    "folder": {
                        "type": "string",
                        "description": "For publish: the remote folder.",
                        "minLength": 1,
                        "maxLength": 200,
                    },
                    "title": {
                        "type": "string",
                        "description": "For publish or rename.",
                        "minLength": 1,
                        "maxLength": 200,
                    },
                    "ttl_hours": {
                        "type": "integer",
                        "description": "Hours online from now. Default 12.",
                        "minimum": 1,
                        "maximum": 72,
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        },
    },
    "group": "sites",
    "effect": True,
    "targets": None,
    "verbatim": ["title"],
}


def capture(root: Path) -> str:
    """Collect all platform capabilities without launching optional services.

    Raises:
        ValueError: a listed tool has no definition.
    """
    project = root / "project"
    project.mkdir()
    state = root / "state"
    trust.trust(project, state)
    options = runtime.RuntimeOptions(channel="interactive", state_dir=state)
    sample = creds.Credentials("https://example.org", "fixture", "fixture", 0)
    with (
        patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root / "config")}),
        patch.object(creds, "load", return_value=sample),
        patch.object(runtime, "preview_browser", return_value="fixture"),
        patch.object(runtime, "site_runtime", return_value="fixture"),
        patch.object(runtime.local_gate, "pdf_available", return_value=True),
    ):
        client = runtime.build_tester_runtime(project, cfg=config.Config(), options=options)
        registry = client.registry
        exported = []
        for name in registry.names():
            op = registry.get(name)
            if op is None:
                raise ValueError(name)
            schema = op.tool_schema()
            if name == "read_guide":
                # The native client embeds this guide independently of the legacy registry.
                reader = schema["function"]
                reader["description"] = (
                    "Read one built-in guide. Batch matching reads and wait for the text "
                    "before dependent work."
                )
                fields = reader["parameters"]["properties"]
                fields["id"]["enum"].append("security_guidance")
                fields["id"]["description"] = "Choose by the work this step requires."
                fields["target"]["description"] = (
                    "For frontend_design only. Default web. Select react, apple or react_apple "
                    "for the requested framework and platform."
                )
                fields["offset"]["description"] = (
                    "Start at zero. Continue at the returned offset with the same id and target."
                )
            elif name == "write_file":
                schema["function"]["description"] = (
                    "Create, change or replace one text file. Send a new file whole, with "
                    "mode=create, when it has fewer than about 12000 characters. Continue a longer "
                    "one with mode=append on the same path and only the next section in content. "
                    "Read a file you did not write before you change it. For mode=edit set find to "
                    "a unique exact fragment smaller than the file and content to its "
                    "replacement. "
                    "mode=write replaces the whole file and needs a reason when the user reviews "
                    "changes. Use literal angle brackets in code. Restore with empty content."
                )
            elif name == "web_search":
                schema["function"]["description"] = (
                    "Search when asked or for changing, uncertain or consequential facts. "
                    "Use results before searching again. Prefer the original paper or abstract. "
                    "Credit snippets and secondary reports as such. For Reddit use reddit_search."
                )
                # The client opens the pages itself, so any server's search will do.
                schema["function"]["parameters"]["properties"]["read"] = {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 3,
                    "description": (
                        "Also open this many top results at once. Use it whenever the answer "
                        "needs what the pages say."
                    ),
                }
            elif name == "web_read":
                schema["function"]["description"] = (
                    "Read by full URL. Use find for passages, reddit_read for post IDs. "
                    "Cite only opened pages. "
                    "Use another source after a challenge or refusal."
                )
            exported.append(
                {
                    "schema": schema,
                    "group": registry.group_for(name),
                    "effect": op.side_effect,
                    "targets": op.targets,
                    "verbatim": sorted(op.verbatim),
                }
            )
        # Only the native client keeps notes between chats on the user's own computer.
        place = next(i for i, tool in enumerate(exported) if tool["group"] == "core")
        exported.insert(place + 2, REMEMBER)
        # Answered without the gateway, so they work with any server.
        exported.extend([TIME_NOW, WEATHER, SITE_LIST, SITE_CHANGE])
        client.agent.release_operations()
        guide = Path(__file__).resolve().parents[1] / "local/guides/system.md"
        system = guide.read_text(encoding="utf-8").rstrip()
        catalog = {"system": system, "tools": exported}
        return json.dumps(catalog, indent=2, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(capture(Path(directory)), end="")
