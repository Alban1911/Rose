#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Injection backend seam.

Rose used to apply skins by driving LTK Manager's runtime overlay patcher.
That path is gone. Skins are now meant to be applied by aligning the chosen
skin's ``.fantome`` into the game's WAD archives on disk, preserving each
slot's ``csz``/``usz``/``XXH3_64`` so the TOC stays byte-identical, then
restoring the originals after the game (WadAlign).

This module is the seam the rest of ``injection`` talks to. During the
cleanup it is a no-op stub: it resolves nothing and applies nothing, so the
app runs and champion select still tracks while the WadAlign integration is
built on top of it (phase 2).
"""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from utils.core.logging import get_logger

log = get_logger()


class WadAlignBackend:
    """Applies prepared mods by patching the game's WADs in place.

    Phase 1: a stub. ``apply_mods`` logs that WadAlign is not wired yet and
    reports failure; ``restore`` and the teardown hooks do nothing. Phase 2
    fills these in with the actual align/apply/restore pipeline.
    """

    def __init__(self, game_dir: Optional[Path] = None) -> None:
        self.game_dir = game_dir
        self.last_injection_timing: Optional[dict] = None

    def apply_mods(
        self,
        mods_dir: Path,
        mod_names: List[str],
        *,
        stop_callback=None,
        timeout: int = 120,
    ) -> bool:
        """Apply the prepared mod folders to the game. Returns True on success.

        Stub: WadAlign is not integrated yet, so this always reports failure.
        """
        log.warning(
            "[BACKEND] WadAlign is not integrated yet - skipping %d mod(s): %s",
            len(mod_names),
            ", ".join(mod_names) if mod_names else "(none)",
        )
        self.last_injection_timing = None
        return False

    def restore(self) -> None:
        """Take any applied patch back out, restoring the original WADs.

        Stub: nothing has been applied, so there is nothing to restore.
        """

    def stop(self) -> None:
        """Stop an in-progress apply (user asked, or leaving champion select)."""

    def shutdown(self) -> None:
        """Release anything held, on app shutdown."""
