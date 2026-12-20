"""Export the Python client's public tools for native builds. No model or login required."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from jarvis import config
from jarvis.client import creds, instructions, runtime, trust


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
                schema["function"]["parameters"]["properties"]["id"]["enum"].append(
                    "security_guidance"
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
        client.agent.release_operations()
        return (
            json.dumps(
                {"system": instructions.SYSTEM, "tools": exported}, indent=2, ensure_ascii=False
            )
            + "\n"
        )


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(capture(Path(directory)), end="")
