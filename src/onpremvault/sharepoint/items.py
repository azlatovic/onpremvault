"""What Microsoft Graph says about one item of a document library."""

import sys
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from onpremvault.sharepoint.quickxor import EMPTY
from onpremvault.text import clean, parse_time


@dataclass(frozen=True, slots=True)
class DriveItem:
    """The parts of a ``driveItem`` that matter here; libraries can have very many of them.

    ``kind`` is ``deleted``, ``folder``, ``file`` or, for things without content that can be
    downloaded, a word that says what it is.
    """

    id: str
    kind: str
    name: str = ""
    parent: str | None = None  # None for the root folder
    is_container: bool = False  # other items can have it as their parent
    size: int = 0
    hash: str | None = None
    mark: str = ""  # tells versions apart if there is no hash
    modified: datetime | None = None
    link: str = ""  # not kept for files
    target: str = ""  # for shortcuts: what they point to

    @property
    def version(self) -> str:
        """Changes when the content changes."""
        return f"{self.hash or self.mark}:{self.size}" if self.kind == "file" else self.mark


def read_item(data: dict[str, Any]) -> DriveItem:
    """Read an answer of Graph."""
    id = data["id"]
    parent = (data.get("parentReference") or {}).get("id")
    parent = sys.intern(parent) if parent else None  # one copy for all files of a folder
    if "root" in data:
        return DriveItem(id, "folder", is_container=True)
    if "deleted" in data:
        return DriveItem(id, "deleted", parent=parent)
    name = clean(data.get("name")) or "_"
    if "folder" in data and not {"package", "remoteItem"} & data.keys():
        return DriveItem(id, "folder", name, parent, is_container=True)

    size = int(data.get("size") or 0)
    link = clean(data.get("webUrl"))
    times = data.get("fileSystemInfo") or data
    modified = parse_time(times.get("lastModifiedDateTime"))
    if remote := data.get("remoteItem"):
        place = (remote.get("parentReference") or {}).get("driveId", "")
        target = f"{place}:{remote.get('id', '')}"
        link = clean(remote.get("webUrl")) or link
        kind, version = "shortcut", f"shortcut:{target}"
        return DriveItem(id, kind, name, parent, False, 0, None, version, modified, link, target)
    if "package" in data:
        kind = clean((data["package"] or {}).get("type")) or "package"
        return DriveItem(id, kind, name, parent, True, 0, None, kind, modified, link)
    if "malware" in data or "file" not in data:
        kind = "malware" if "malware" in data else "item"
        return DriveItem(id, kind, name, parent, False, 0, None, kind, modified, link)

    hash = ((data["file"] or {}).get("hashes") or {}).get("quickXorHash")
    if not hash and size == 0:
        hash = EMPTY
    # Without a hash, any change of the file or its columns counts as new content.
    mark = "" if hash else f"etag:{data.get('eTag') or data.get('lastModifiedDateTime')}"
    return DriveItem(id, "file", name, parent, False, size, hash, mark, modified)
