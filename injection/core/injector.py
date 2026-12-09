#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Skin injector.

Resolves the chosen skin from the stored library, prepares it (and its
loading-screen name mod), and hands it to the injection backend
(injection.core.backend) to apply. The backend used to be LTK Manager's
overlay patcher; it is now WadAlign, which patches the game's WADs on disk.
"""

import time
import shutil
from pathlib import Path
from typing import Callable, List, Optional

from utils.core.logging import get_logger
from utils.core.paths import get_classic_skins_dir, get_skins_dir, get_injection_dir
from utils.core.issue_reporter import report_issue
from utils.core.junction import safe_remove_entry

from ..classic import to_classic_champion_id, to_library_id, to_library_skin_name
from ..config.config_manager import ConfigManager
from ..game.game_detector import GameDetector
from ..mods.zip_resolver import ZipResolver
from ..mods.mod_manager import ModManager
from ..loadingname.loading_name import build as build_loading_name, parent_skin_id, parse_skin_id
from .backend import WadAlignBackend

log = get_logger()


class SkinInjector:
    """Prepares a skin and applies it through the injection backend."""

    def __init__(self, tools_dir: Path = None, mods_dir: Path = None, zips_dir: Path = None, game_dir: Optional[Path] = None):
        # tools_dir is accepted for backward compatibility and ignored: the
        # WadAlign backend needs no external tools directory.
        del tools_dir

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
        self.backend = WadAlignBackend(self.game_dir)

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

    def _apply(self, mod_names: List[str], timeout: int = 120, stop_callback=None) -> int:
        """Apply the prepared mods through the backend. Returns 0 on success."""
        ok = self.backend.apply_mods(self.mods_dir, mod_names, stop_callback=stop_callback, timeout=timeout)
        self.last_injection_timing = self.backend.last_injection_timing
        return 0 if ok else 1

    def prepare_skin_mods(
        self,
        skin_name: str,
        target_dir: Path,
        chroma_id: int = None,
        champion_name: str = None,
        champion_id: int = None,
        classic: bool = False,
        report: bool = True,
    ) -> Optional[List[str]]:
        """Put the skin (and its loading screen name mod) into *target_dir*.

        Returns the mod folder names, or None when the skin is not on this PC
        (report=False keeps that out of Troubleshooting: the staging during the
        countdown leaves the reporting to the injection).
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
            log.error(f"[INJECT] Skin '{skin_name}' not found in {skins_dir}")
            if report:
                report_issue(
                    "SKIN_ZIP_NOT_FOUND",
                    "error",
                    "Injection failed: skin file not found on your PC."
                    if not classic else "Injection failed: this skin has no Rift Classic version on your PC.",
                    details={"skin": skin_name},
                    hint="Download the skin first, or check your skins folder.",
                )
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
        mod_names = [mod_folder.name]

        # An injected skin runs as the champion's default one, so the loading screen prints the champion's name. This
        # adds a mod that puts the skin's name there instead, built from the player's own game files (their language,
        # their patch). It never fails the injection: without it the screen simply reads as it did before.
        # A chroma shows its skin's name ("Arcana Aurora", not "Arcana Aurora (Rose Quartz)").
        loading_name_mod = build_loading_name(
            self.game_dir, Path(target_dir), mod_folder,
            parent_skin_id(zp, parse_skin_id(skin_name, champion_id)),
        )
        if loading_name_mod:
            mod_names.append(loading_name_mod)
        return mod_names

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
    ) -> bool:
        """Inject a single skin (with optional chroma and party mods)."""
        injection_start_time = time.time()

        # Clean the mods directory, then link the new skin
        clean_start = time.time()
        self._clean_mods_dir()
        clean_duration = time.time() - clean_start
        log.debug(f"[INJECT] Directory cleanup took {clean_duration:.2f}s")

        extract_start = time.time()
        prepared = self.prepare_skin_mods(
            skin_name, self.mods_dir, chroma_id=chroma_id, champion_name=champion_name,
            champion_id=champion_id, classic=classic,
        )
        if prepared is None:
            return False
        extract_duration = time.time() - extract_start
        log.debug(f"[INJECT] Preparing the skin took {extract_duration:.2f}s")

        # Create list of mods to inject (our skin + optional party/extra mods)
        mod_names = list(prepared)

        if extra_mods_callback:
            try:
                extra = extra_mods_callback(self)
                if extra:
                    mod_names.extend(extra)
                    log.info(f"[INJECT] Including {len(extra)} party/extra mod(s): {', '.join(extra)}")
            except Exception as e:
                log.warning(f"[INJECT] Extra mods callback failed: {e}")

        # Apply through the backend
        result = self._apply(mod_names, timeout, stop_callback)

        total_duration = time.time() - injection_start_time

        if result == 0:
            log.info(f"[INJECT] Completed in {total_duration:.2f}s")
        else:
            log.warning(f"[INJECT] Failed after {total_duration:.2f}s")
            report_issue(
                "INJECTION_FAILED",
                "warning",
                "Injection failed.",
                details={"total_s": f"{total_duration:.2f}", "skin": skin_name},
                hint="Check Rose logs for details, then retry.",
            )

        return result == 0

    def inject_extra_mods(
        self,
        extra_mods_callback: Callable[["SkinInjector"], List[str]],
        timeout: int = 120,
        stop_callback=None,
    ) -> bool:
        """Inject only extra mods (e.g. party members' skins), without a skin of our own."""
        self._clean_mods_dir()

        try:
            mod_names = extra_mods_callback(self) or []
        except Exception as e:
            log.warning(f"[INJECT] Extra mods callback failed: {e}")
            return False
        if not mod_names:
            log.info("[INJECT] No party/extra mods to inject")
            return False

        log.info(f"[INJECT] Injecting {len(mod_names)} party/extra mod(s): {', '.join(mod_names)}")
        result = self._apply(mod_names, timeout, stop_callback)
        if result != 0:
            log.warning(f"[INJECT] Party/extra mods injection failed with code {result}")
        return result == 0

    def inject_mods_only(self, timeout: int = 60, stop_callback=None) -> bool:
        """Disabled: installed mods folder removed"""
        log.warning("[INJECT] Mods-only injection is disabled (installed mods folder removed)")
        return False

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

            if result == 0:
                log.info(f"[INJECT] Test injection completed in {total_duration:.2f}s")
                return True
            else:
                log.error(f"[INJECT] Test injection failed with code: {result}")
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

    def stop_overlay_process(self):
        """Stop the current apply"""
        self.backend.stop()

    def kill_all_runoverlay_processes(self):
        """Tear down any applied patch (for ChampSelect cleanup)"""
        self.backend.restore()

    def kill_all_modtools_processes(self):
        """Release the backend (for application shutdown)"""
        self.backend.shutdown()

    def stop_injection_by_user(self):
        """Stop the running injection at the user's request"""
        self.backend.stop()
