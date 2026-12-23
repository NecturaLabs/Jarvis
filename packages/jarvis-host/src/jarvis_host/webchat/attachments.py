"""What a request of Jarvis Web says of the pictures that came with it."""

from typing import TYPE_CHECKING
from uuid import uuid4

from jarvis_host.webchat import workspaces

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.pictures import Picture

UNREAD_PICTURES = (
    "The pictures sent with this message could not be read, so there is nothing to look at. "
    "Attach them again."
)


def attachment_note(root: Path, pictures: list[Picture]) -> str:
    """Stage checked copies with generated names in the isolated workspace."""
    if not pictures:
        return ""
    names: list[str] = []
    for image in pictures:
        suffix = "png" if image.mime == "image/png" else "jpg"
        name = f"attachments/{uuid4().hex}.{suffix}"
        try:
            workspaces.create_file(root, name, image.data)
        except OSError, ValueError, workspaces.WorkspaceTooLargeError:
            name = "unavailable"
        names.append(name)
    return "\nAttached files in message order: " + ", ".join(names) + "."
