#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from utils.core.junction import is_junction, link_or_extract, safe_remove_entry


@dataclass(frozen=True)
class RoseFile:
    """A mod file (an archive, or a folder) Rose stores and links into an
    injection's mods folder."""

    path: Path
    linked_name: str

    @classmethod
    def at(cls, path: Path) -> "RoseFile":
        """The mod at *path*, linked under its own name: a folder's, an
        archive's without its extension."""
        path = Path(path)
        return cls(path, path.name if path.is_dir() else path.stem)

    @property
    def available(self) -> bool:
        """Whether its file is still there."""
        return self.path.exists()

    def put(self, mods_dir: Path) -> Optional[str]:
        """Link (or extract) the file into *mods_dir* and return its name
        there; None when the file is gone or nothing landed. Raises OSError
        when it cannot be linked."""
        if not self.path.exists():
            return None
        dest = Path(mods_dir) / self.linked_name
        if dest.exists() or is_junction(dest):
            safe_remove_entry(dest)
        link_or_extract(self.path, dest)
        return self.linked_name if dest.exists() or is_junction(dest) else None

    def plugin_fields(self) -> dict:
        """What the plugins' listings say about where the saved mod is:
        missing when its stored file is gone."""
        return {"missing": not self.available}


# Where an injection takes a saved mod from: every saved mod is a file Rose stores
ModSource = RoseFile
