#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Skin injector.

Resolves the chosen skin from the stored library, prepares it, and hands it
to the injection backend (injection.core.backend, WadAlign), which patches
the game's WADs on disk.
"""

import time
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Callable, List, Optional

from utils.core.logging import get_logger
from utils.core.paths import get_classic_skins_dir, get_skins_dir, get_injection_dir
from utils.core.junction import safe_remove_entry

from ..classic import to_classic_champion_id, to_library_id, to_library_skin_name
from ..config.config_manager import ConfigManager
from ..game.game_detector import GameDetector
from ..mods.zip_resolver import ZipResolver
from ..mods.mod_manager import ModManager
from .backend import WadAlignBackend
from .results import (
    FAILED,
    FRIENDS_SKIN,
    MISSING,
    NO_CLASSIC,
    InjectionResult,
    Part,
    report_left_out,
    settle,
    skin_label,
)

log = get_logger()


class SkinInjector:
    """Prepares a skin and applies it through the injection backend."""

    def __init__(self, mods_dir: Path = None, zips_dir: Path = None, game_dir: Optional[Path] = None,
                 map_id_source: Optional[Callable[[], Optional[int]]] = None):
        # Use user data directory for mods and skins to avoid permission issues
        self.mods_dir = mods_dir or get_injection_dir() / "mods"
        self.zips_dir = zips_dir or get_skins_dir()

        # Initialize managers
        self.config_manager = ConfigManager()
        self.game_detector = GameDetector(self.config_manager)

        # Only detect if game_dir not provided - never use invalid fallback paths
        if game_dir is not None:
            self.game_dir = game_dir
            # If game_dir provided, try to detect client_dir
            _, self.client_dir = self.game_detector.detect_paths()
        else:
            self.game_dir, self.client_dir = self.game_detector.detect_paths()

        # Create directories if they don't exist
        self.mods_dir.mkdir(parents=True, exist_ok=True)
        self.zips_dir.mkdir(parents=True, exist_ok=True)

        # Resolvers for the stored skin library
        self.zip_resolver = ZipResolver(self.zips_dir)
        # Rift Classic skins (LeagueSkins' classic/ folder, keyed by Classic champion IDs)
        self.classic_dir = get_classic_skins_dir()
        self.classic_resolver = ZipResolver(self.classic_dir)
        self.mod_manager = ModManager(self.mods_dir)

        # The backend that applies prepared mods to the game
        self.backend = WadAlignBackend(self.game_dir, map_id_source)

        # Store last injection timing data
        self.last_injection_timing = None

    def _resolve_zip(self, zip_arg: str, chroma_id: int = None, skin_name: str = None, champion_name: str = None, champion_id: int = None, classic: bool = False) -> Optional[Path]:
        """Resolve a ZIP by name or path with fuzzy matching (from the Classic library in Rift Classic)"""
        if classic:
            zip_arg, chroma_id, champion_id = self._classic_library_ids(zip_arg, chroma_id, champion_id)
            return self.classic_resolver.resolve_zip(zip_arg, chroma_id, zip_arg, champion_name, champion_id)
        return self.zip_resolver.resolve_zip(zip_arg, chroma_id, skin_name, champion_name, champion_id)

    def _classic_library_ids(self, skin_name: str, chroma_id: Optional[int], champion_id: Optional[int]):
        """The names the Classic library stores a skin under: champions under their
        Classic ID, each skin under the regular or the Classic ID (see injection.classic)"""
        champion_id = to_classic_champion_id(champion_id)
        champion_dir = self.classic_dir / str(champion_id)
        return to_library_skin_name(champion_dir, skin_name), to_library_id(champion_dir, chroma_id), champion_id

    def _clean_mods_dir(self):
        """Clean the mods directory"""
        self.mod_manager.clean_mods_dir()

    def _link_archive(self, zp: Path) -> Path:
        """Put a skin archive into the mod directory (ModManager.link_archive)"""
        return self.mod_manager.link_archive(zp)

    def _apply(self, mod_names: List[str], timeout: int = 120, stop_callback=None) -> InjectionResult:
        """Apply the prepared mods through the backend: what became of each."""
        result = self.backend.apply_mods(self.mods_dir, mod_names, stop_callback=stop_callback, timeout=timeout)
        self.last_injection_timing = self.backend.last_injection_timing
        return result

    def prepare_skin_mods(
        self,
        skin_name: str,
        target_dir: Path,
        chroma_id: int = None,
        champion_name: str = None,
        champion_id: int = None,
        classic: bool = False,
    ) -> Optional[List[str]]:
        """Put the skin into *target_dir*.

        Returns the mod folder names, or None when the skin is not on this PC.
        """
        resolver, skins_dir = self.zip_resolver, self.zips_dir
        if classic:
            skin_name, chroma_id, champion_id = self._classic_library_ids(skin_name, chroma_id, champion_id)
            resolver, skins_dir = self.classic_resolver, self.classic_dir

        # Find the skin ZIP (with chroma support)
        # Extract base skin name (remove skin ID if present) for chroma path construction
        base_skin_name = skin_name
        if skin_name and skin_name.split()[-1].isdigit():
            base_skin_name = ' '.join(skin_name.split()[:-1])

        zp = resolver.resolve_zip(skin_name, chroma_id, base_skin_name, champion_name, champion_id)
        if not zp:
            log.error(f"[INJECT] Skin '{skin_name}' not found in {skins_dir}"
                      + (" (it has no Rift Classic version there)" if classic else ""))
            avail_zip = list(skins_dir.rglob('*.zip'))
            avail_fantome = list(skins_dir.rglob('*.fantome'))
            avail = avail_zip + avail_fantome
            if avail:
                log.info("[INJECT] Available skins (first 10):")
                for a in avail[:10]:
                    log.info(f"  - {a.name}")
            return None

        log.debug(f"[INJECT] Using skin file: {zp}")
        mod_manager = self.mod_manager if Path(target_dir) == self.mods_dir else ModManager(Path(target_dir))
        mod_folder = mod_manager.link_archive(zp)
        return [mod_folder.name]

    def inject_skin(
        self,
        skin_name: str,
        timeout: int = 120,
        stop_callback=None,
        chroma_id: int = None,
        champion_name: str = None,
        champion_id: int = None,
        extra_mods_callback: Optional[Callable[["SkinInjector"], List[str]]] = None,
        classic: bool = False,
        owned: bool = False,
    ) -> InjectionResult:
        """Inject a single skin (with optional chroma and party mods).

        The result is true when that skin is in the game, whatever became of
        the party/extra mods. When it is not on this PC, they are still
        applied: they do not depend on it. *owned*: the client shows the skin
        by itself, so nothing is missing without its archive.
        """
        injection_start_time = time.time()

        # Clean the mods directory, then link the new skin
        clean_start = time.time()
        self._clean_mods_dir()
        clean_duration = time.time() - clean_start
        log.debug(f"[INJECT] Directory cleanup took {clean_duration:.2f}s")

        extract_start = time.time()
        skin = Part(skin_label(skin_name, champion_name or ""), needed=not owned)
        try:
            prepared = self.prepare_skin_mods(
                skin_name, self.mods_dir, chroma_id=chroma_id, champion_name=champion_name,
                champion_id=champion_id, classic=classic,
            )
            if prepared:
                skin.name = prepared[0]
                log.debug(f"[INJECT] Preparing the skin took {time.time() - extract_start:.2f}s")
            else:
                skin.reason = NO_CLASSIC if classic else MISSING
        except Exception as e:  # noqa: BLE001 - the friends' skins do not depend on ours
            skin.reason = FAILED
            log.error(f"[INJECT] {skin.label} could not be prepared: {e}", exc_info=True)

        # Create list of mods to inject (our skin + optional party/extra mods)
        parts = [skin] + self._extra_parts(extra_mods_callback)
        names = [part.name for part in parts if part.name is not None]

        # Apply through the backend
        result = self._apply(names, timeout, stop_callback) if names else InjectionResult()
        settle(parts, result)
        if skin.name is None:
            result = replace(result, left_out={**result.left_out, skin_name: skin.reason})
        result = replace(result, skin=skin.name or skin_name)

        total_duration = time.time() - injection_start_time
        if result:
            log.info(f"[INJECT] Completed in {total_duration:.2f}s")
        else:
            log.warning(f"[INJECT] {skin.label} not applied, after {total_duration:.2f}s")
        report_left_out(parts)
        return result

    def inject_extra_mods(
        self,
        extra_mods_callback: Callable[["SkinInjector"], List[str]],
        timeout: int = 120,
        stop_callback=None,
    ) -> InjectionResult:
        """Inject only extra mods (e.g. party members' skins), without a skin of our own."""
        self._clean_mods_dir()
        parts = self._extra_parts(extra_mods_callback)
        if not parts:
            log.info("[INJECT] No party/extra mods to inject")
            return InjectionResult()

        result = self._apply([part.name for part in parts], timeout, stop_callback)
        settle(parts, result)
        report_left_out(parts)
        return result

    def _extra_parts(self, extra_mods_callback) -> List[Part]:
        """What *extra_mods_callback* puts in the mods folder beside our own skin."""
        if not extra_mods_callback:
            return []
        try:
            names = extra_mods_callback(self) or []
        except Exception as e:
            log.warning(f"[INJECT] Extra mods callback failed: {e}")
            return []
        if names:
            log.info(f"[INJECT] Including {len(names)} party/extra mod(s): {', '.join(names)}")
        return [Part(FRIENDS_SKIN, name) for name in names]

    def inject_skin_for_testing(self, skin_name: str) -> bool:
        """Inject a skin for testing - prepares and applies it through the backend"""
        try:
            log.debug(f"[INJECT] Starting test injection for: {skin_name}")

            # Find the skin ZIP
            zp = self._resolve_zip(skin_name)
            if not zp:
                log.error(f"[INJECT] Skin '{skin_name}' not found in {self.zips_dir}")
                return False

            log.debug(f"[INJECT] Using skin file: {zp}")

            # Clean and link
            injection_start_time = time.time()
            self._clean_mods_dir()

            mod_folder = self._link_archive(zp)
            if not mod_folder:
                log.error(f"[INJECT] Failed to link skin: {skin_name}")
                return False

            result = self._apply([mod_folder.name])
            total_duration = time.time() - injection_start_time

            if result:
                log.info(f"[INJECT] Test injection completed in {total_duration:.2f}s")
                return True
            else:
                log.error(f"[INJECT] Test injection failed: {result.left_out}")
                return False

        except Exception as e:
            log.error(f"[INJECT] Test injection failed: {e}")
            return False

    def clean_system(self) -> bool:
        """Clean the injection system"""
        try:
            if self.mods_dir.exists():
                # Remove entries individually so junctions are unlinked safely
                for entry in self.mods_dir.iterdir():
                    safe_remove_entry(entry)
                shutil.rmtree(self.mods_dir, ignore_errors=True)
            # Left by Rose 1.5.10 and older, whose patcher built its overlay there
            overlay_dir = self.mods_dir.parent / "overlay"
            if overlay_dir.exists():
                shutil.rmtree(overlay_dir, ignore_errors=True)
            log.debug("[INJECT] System cleaned successfully")
            return True
        except Exception as e:
            log.error(f"[INJECT] Failed to clean system: {e}")
            return False

    def stop_injection(self):
        """The injection is over (the game ended, the user stopped it): take the skin out"""
        self.backend.stop()

    def restore_game_files(self):
        """Take any applied skin back out of the game's files (for ChampSelect cleanup)"""
        self.backend.restore()

    def watch_game_exit(self):
        """The game started: its files are restored as soon as its process exits"""
        self.backend.watch_game()

    def shutdown(self):
        """Release the backend (for application shutdown)"""
        self.backend.shutdown()
