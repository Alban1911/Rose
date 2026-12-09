"""
Game Index Sequence
Indexes the game's files and prepares the stored mods, once per game version
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from utils.core.logging import get_logger, get_named_logger

log = get_logger()
updater_log = get_named_logger("updater", prefix="log_updater")


class GameIndexSequence:
    """After a game update: which BIN holds each object (GameData edits read
    it) and each stored mod's placement, made before Rose opens so a game's
    injection only reuses them. Takes about a minute once per game version,
    and a moment otherwise."""

    def perform(self, dialog) -> None:
        try:
            from injection.config.config_manager import ConfigManager
            from injection.core.backend import prepare_game

            game_dir = ConfigManager().load_league_path()
        except Exception as e:  # noqa: BLE001 - Rose does it in the background then
            log.debug(f"[LAUNCHER] Game index skipped: {e}")
            return
        if not game_dir:
            updater_log.info("Game index skipped: the game's folder is not known yet.")
            return

        updater_log.info("Checking the game index.")
        dialog.clear_transfer_text()
        dialog.set_detail("Checking the game's files…")
        dialog.set_status("Checking the game index…")
        dialog.reset_progress()
        dialog.pump_messages()

        def status(text: str, percent: Optional[int]) -> None:
            dialog.set_status(text)
            if percent is not None:
                dialog.set_progress(max(0, min(100, percent)))
            dialog.pump_messages()

        try:
            prepare_game(Path(game_dir), status)
        except Exception as e:  # noqa: BLE001 - Rose does it in the background then
            log.warning(f"[LAUNCHER] Could not index the game: {e}")
            updater_log.warning(f"Game index failed: {e}")
            return
        dialog.set_status("Game index ready.")
        dialog.set_progress(100)
        dialog.pump_messages()
        updater_log.info("Game index ready.")
