#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
What an injection put into the game, and what it left out.

An injection writes what it can: a skin that is not ready does not keep the map
out of the game. "It worked" is then not enough to say, remember (Historic
mode) or explain (Troubleshooting) what the game got: the result names each mod.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

from utils.core.issue_reporter import report_issue
from utils.core.logging import get_logger

log = get_logger()

# Why a mod is not in the game. Troubleshooting words them by these names
# (ROSE-SettingsPanel), and they are written in rose_diagnostics.txt
MISSING = "MISSING"
NO_CLASSIC = "NO_CLASSIC"
WITHOUT_SKIN = "WITHOUT_SKIN"
NEEDS_REFRESH = "NEEDS_REFRESH"
NOT_READY = "NOT_READY"
NOT_PLACED = "NOT_PLACED"
FAILED = "FAILED"
# Nothing was written, for a reason reported by itself (the game was already
# running, a file was locked), or because the game is off: not said again
NOT_WRITTEN = "NOT_WRITTEN"

REASONS = {
    MISSING: "its file is not on this PC",
    NO_CLASSIC: "it has no Rift Classic version on this PC",
    WITHOUT_SKIN: "it goes with the skin it is made for, which is left out",
    NEEDS_REFRESH: "it needs a refresh for this game version",
    NOT_READY: "it was not ready in time",
    NOT_PLACED: "it does not fit this game version, or beside the other mods",
    FAILED: "an error, in the log",
    NOT_WRITTEN: "nothing was written into the game",
}

ISSUE_CODE = "MODS_NOT_APPLIED"
FRIENDS_SKIN = "a friend's skin"


@dataclass(frozen=True)
class InjectionResult:
    """What one injection did with each mod it was given, by its name in the
    injection's mods folder.

    It is true when the injection did what it was for: with *skin*, when that
    skin is in the game, whatever else is; without, when anything is.
    """

    applied: Tuple[str, ...] = ()
    left_out: Dict[str, str] = field(default_factory=dict)  # name -> reason
    skin: Optional[str] = None

    @classmethod
    def nothing(cls, names: Iterable[str], reason: str) -> "InjectionResult":
        return cls(left_out={name: reason for name in names})

    def __bool__(self) -> bool:
        return self.skin in self.applied if self.skin is not None else bool(self.applied)

    def why(self, name: str) -> Optional[str]:
        """Why *name* is not in the game, None when it is."""
        return None if name in self.applied else self.left_out.get(name, FAILED)


@dataclass
class Part:
    """One thing the player selected, on its way into the game."""

    label: str
    name: Optional[str] = None  # in the injection's mods folder, once it is there
    reason: Optional[str] = None  # why it is not in the game
    needed: bool = True  # whether the player misses it when it is not

    @property
    def applied(self) -> bool:
        return self.name is not None and self.reason is None


def settle(parts: Iterable[Part], result: InjectionResult) -> None:
    """Note on the *parts* that were given to the injection what it did with them."""
    for part in parts:
        if part.name is not None and part.reason is None:
            part.reason = result.why(part.name)


def skin_label(archive: str, champion_name: str = "") -> str:
    """How the skin of *archive* ("skin_895011") is called in the logs and
    reports: "Nilah 895011"."""
    kind, _, skin_id = str(archive).partition("_")
    return f"{champion_name or kind} {skin_id}" if skin_id else kind


def report_left_out(parts: Iterable[Part]) -> List[Part]:
    """Log what is not in the game and tell Troubleshooting, once per
    injection: it shows the last report. Those parts, without the ones the
    player does not miss (Part.needed)."""
    left_out = [part for part in parts if part.reason is not None and part.needed]
    for part in left_out:
        log.warning("[INJECT] Not in this game: %s (%s)", part.label, REASONS.get(part.reason, part.reason))
    said = [part for part in left_out if part.reason != NOT_WRITTEN]
    if said:
        report_issue(
            ISSUE_CODE,
            "warning",
            _REPORT + ", ".join(f"{part.label} ({part.reason})" for part in said),
        )
    return left_out


_REPORT = "Not applied in this game: "
_REPORTED = re.compile(rf"(.+?) \(({'|'.join(REASONS)})\)(?:, |$)")


def read_report(message: str) -> List[Dict[str, str]]:
    """The mods and reasons a report of report_left_out names, for
    Troubleshooting. A mod's own name may hold commas and parentheses."""
    if not message.startswith(_REPORT):
        return []
    return [{"name": name, "reason": reason} for name, reason in _REPORTED.findall(message[len(_REPORT):])]
