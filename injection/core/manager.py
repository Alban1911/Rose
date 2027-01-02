#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Injection Manager
Manages the injection process and coordinates with UI detection system.

Injection goes through the SkinInjector to the WadAlign backend
(injection.core.backend), at the injection threshold.
"""

import threading
import time
import sys
from pathlib import Path
from typing import List, Optional

from config import (
    INJECTION_LOCK_TIMEOUT_S,
)
from utils.core.logging import get_logger, log_action, log_success
from utils.core.utilities import is_default_skin
from utils.core.issue_reporter import report_issue

from .injector import SkinInjector
from ..classic import is_classic_game_mode
from ..config.threshold_manager import ThresholdManager

log = get_logger()

# What a party-skins-only injection is called in the logs and issue reports
PARTY_SKINS_LABEL = "party skins"


# Where the selection is the next game's: before it, no skin is known yet
_CHAMP_SELECT_PHASES = ("ChampSelect", "FINALIZATION")


def selected_mod_paths(state, map_id: Optional[int] = None) -> List[Path]:
    """The files of the custom mods selected for the next game: the custom
    skin, the map, font and announcer, and the other mods. With *map_id*,
    those of a game on that map: the map mod selected for it (one per map)."""
    if state is None:
        return []
    map_mod = getattr(state, "selected_map_mod", None)
    if map_id is not None and isinstance(getattr(state, "selected_map_mods", None), dict):
        map_mod = state.selected_map_mods.get(map_id)
    selected = [getattr(state, "selected_custom_mod", None), map_mod,
                getattr(state, "selected_font_mod", None), getattr(state, "selected_announcer_mod", None)]
    selected += list(getattr(state, "selected_other_mods", None) or [])
    paths = []
    for mod in selected:
        path = _mod_file(mod)
        if path is not None and path not in paths:
            paths.append(path)
    return paths


def _mod_file(mod) -> Optional[Path]:
    """The file of a selected mod (its source's), when it is there."""
    source = mod.get("source") if isinstance(mod, dict) else None
    path = getattr(source, "path", None)
    return Path(path) if path is not None and Path(path).is_file() else None


class InjectionManager:
    """Manages skin injection with automatic triggering"""

    def __init__(self, mods_dir: Path = None, zips_dir: Path = None, game_dir: Optional[Path] = None, shared_state=None):
        self.mods_dir = mods_dir
        self.zips_dir = zips_dir
        self.game_dir = game_dir
        self.shared_state = shared_state  # Reference to shared state for accessing UISkinThread
        if shared_state is not None and hasattr(shared_state, "selection_listener"):
            shared_state.selection_listener = self.prepare_selection
        self.injector = None  # Will be initialized lazily
        self.last_skin_name = None
        self.last_injection_time = 0.0
        self.injection_lock = threading.Lock()
        self._initialized = False
        self.current_champion = None
        self._injection_in_progress = False  # Track if injection is running
        self._cleanup_in_progress = False  # Track if cleanup is running
        self._cleanup_lock = threading.Lock()  # Lock for cleanup operations

        # Initialize managers
        self.threshold_manager = ThresholdManager(shared_state)
        self.injection_threshold = self.threshold_manager.injection_threshold

    def _refresh_injection_threshold(self) -> None:
        """Reload injection threshold from config so tray changes apply immediately."""
        self.injection_threshold = self.threshold_manager.refresh()

    def refresh_injection_threshold(self) -> float:
        """Public helper to reload injection threshold from config."""
        self._refresh_injection_threshold()
        return self.injection_threshold

    def _ensure_initialized(self):
        """Initialize the injector lazily when first needed"""
        if not self._initialized:
            with self.injection_lock:
                if not self._initialized:  # Double-check inside lock
                    log_action(log, "Initializing injection system...", "")
                    self.injector = SkinInjector(
                        self.mods_dir, self.zips_dir, self.game_dir,
                        map_id_source=lambda: getattr(self.shared_state, "current_map_id", None),
                    )
                    # Only mark as initialized if we have a valid game directory
                    if self.injector.game_dir is not None:
                        self._initialized = True
                        log_success(log, "Injection system initialized successfully", "")
                        # The mods selected before it was ready (those Rose
                        # remembers from the last session): noted, and built
                        # when the selection is next needed, not at startup
                        self.injector.backend.plan_base(
                            lambda map_id: selected_mod_paths(self.shared_state, map_id), start=False)
                    else:
                        log.error("[INJECT] Cannot initialize injection system - League game directory not found")
                        log.error("[INJECT] Please ensure League Client is running or manually set the path in config.ini")
                        report_issue(
                            "LEAGUE_DIR_NOT_FOUND",
                            "error",
                            "Injection unavailable: League path not found.",
                            hint="Start League Client, or set the game path in Settings.",
                        )
                        self._initialized = False

    def prepare_selection(self, *_changed):
        """The selection changed (a skin, a chroma, a mod picked) or the loadout
        countdown began: build its patch ahead in the background, so the
        injection at the threshold only writes it."""
        if not self._initialized or self.injector is None:
            return
        # The host WADs (Global and the map's) are the big ones a patch changes:
        # start copying them as soon as the map is known / the countdown begins,
        # so the threshold does not have to.
        if not _changed or "current_map_id" in _changed:
            self.injector.backend.prefetch_hosts()
        if getattr(self.shared_state, "is_swiftplay_mode", False):
            # Swiftplay picks two champions in the lobby and has no single
            # locked champion: its patch is prepared from the extracted mods
            # (prepare_swiftplay_mods), not from a hovered skin.
            return
        # The mods every game shares: built for every map now, in the background
        self.injector.backend.plan_base(lambda map_id: selected_mod_paths(self.shared_state, map_id))
        self.injector.backend.prepare(self._selection_packages)

    def prepare_swiftplay_mods(self, mod_names: List[str]) -> None:
        """Build ahead the patch for the mods extracted for a Swiftplay game:
        both champions picked in the lobby. The game takes one of them; the
        patch holds both, so the injection at game start only writes it."""
        if not self._initialized or self.injector is None:
            return
        mods_dir = Path(self.injector.mods_dir)
        packages = [mods_dir / name for name in mod_names]
        if not packages:
            return
        self.injector.backend.prepare(lambda: list(packages))

    def _selection_packages(self) -> List[Path]:
        """The packages the threshold applies in the usual case: the selected
        skin (unless owned or the default), then the selected custom mods.
        A different case only misses the patch built ahead."""
        state = self.shared_state
        if getattr(state, "phase", None) not in _CHAMP_SELECT_PHASES:
            return []  # no champion, no skin yet: the champ select builds it
        paths: List[Path] = []
        skin_id = getattr(state, "last_hovered_skin_id", None)
        champion_id = getattr(state, "locked_champ_id", None) or getattr(state, "hovered_champ_id", None)
        if skin_id and int(skin_id) >= 1000:
            # A skin ID starts with its champion's ID (157055 -> 157): use that
            # rather than a locked champion that can still be the previous one
            # during a champion exchange.
            champion_id = int(skin_id) // 1000 or champion_id
        if (skin_id and champion_id and not is_default_skin(skin_id)
                and skin_id not in (getattr(state, "owned_skin_ids", None) or set())
                and not is_classic_game_mode(getattr(state, "current_game_mode", None))):
            skin = self.injector._resolve_zip(f"skin_{skin_id}", champion_id=champion_id)
            if skin is not None:
                paths.append(Path(skin))
        mods = [p for p in selected_mod_paths(state) if p not in paths]
        custom = _mod_file(getattr(state, "selected_custom_mod", None))
        if paths and custom in mods:
            # The custom skin goes before the skin it is put on, as in the
            # injection: the files both change are the custom skin's
            mods.remove(custom)
            paths.insert(0, custom)
        return paths + mods + self._party_packages()

    def _party_packages(self) -> List[Path]:
        """Friends' skins in Party Mode, which the injection adds after our
        own selection: built ahead with it, or the threshold would write the
        patch that is ready, without them."""
        party_manager = getattr(self.shared_state, "party_manager", None)
        if not party_manager or not getattr(party_manager, "enabled", False):
            return []
        try:
            from party.integration.injection_hook import PartyInjectionHook

            hook = PartyInjectionHook(party_manager, self.shared_state, self)
            return hook.party_packages(self.injector) if hook.is_enabled() else []
        except Exception as e:  # noqa: BLE001 - the threshold then builds what is missing
            log.debug(f"[INJECT] Friends' skins not built ahead: {e}")
            return []

    def on_champion_locked(self, champion_name: str, champion_id: int = None, owned_skin_ids: set = None):
        """Called when a champion is locked"""
        if not champion_name:
            log.debug("[INJECT] on_champion_locked called with empty champion name")
            return

        log.info(f"[INJECT] on_champion_locked called for: {champion_name} (id={champion_id})")
        self._ensure_initialized()

        # Track current champion
        if self.current_champion != champion_name:
            self.current_champion = champion_name
            log.debug(f"[INJECT] Champion locked: {champion_name}")

    def update_skin(self, skin_name: str):
        """Update the current skin and potentially trigger injection"""
        if not skin_name:
            log.debug("[INJECT] No skin name available - skipping injection (mods-only flow disabled)")
            return

        self._ensure_initialized()
        self.refresh_injection_threshold()

        # Don't attempt injection if system isn't properly initialized
        if not self._initialized or self.injector is None or self.injector.game_dir is None:
            return

        with self.injection_lock:
            current_time = time.time()

            elapsed = current_time - self.last_injection_time
            if self.last_injection_time and elapsed < self.injection_threshold:
                remaining = self.injection_threshold - elapsed
                log.debug(f"[INJECT] Skipping injection for '{skin_name}' (cooldown {remaining:.2f}s remaining)")
                report_issue(
                    "INJECTION_SKIPPED_COOLDOWN",
                    "info",
                    "Injection skipped (cooldown still active).",
                    details={
                        "remaining_s": f"{remaining:.2f}",
                        "threshold_s": f"{self.injection_threshold:.2f}",
                        "skin": skin_name,
                    },
                    hint="Wait a bit, or lower the Injection Cooldown/Threshold in Settings.",
                )
                return

            # Disconnect from UIA window when injection threshold triggers
            # (launcher closes when game starts, so the window is gone)
            if self.shared_state and self.shared_state.ui_skin_thread:
                try:
                    self.shared_state.ui_skin_thread.force_disconnect()
                except Exception as e:
                    log.debug(f"[INJECT] Failed to disconnect UIA: {e}")

            success = self.injector.inject_skin(
                skin_name,
                stop_callback=None,
            )

            if success:
                self.last_skin_name = skin_name
                self.last_injection_time = current_time

    def on_loadout_countdown(self, seconds_remaining: int):
        """Called during loadout countdown - no longer used (monitor starts with injection)"""
        pass

    def inject_skin_immediately(self, skin_name: str, stop_callback=None, chroma_id: int = None, champion_name: str = None, champion_id: int = None) -> bool:
        """Immediately inject a specific skin (with optional chroma)"""
        # Base skins (skinId 0, or champion_id * 1000) need no injection.
        if skin_name and skin_name.startswith("skin_"):
            try:
                skin_id_str = skin_name.split("_")[1] if "_" in skin_name else None
                if skin_id_str:
                    skin_id = int(skin_id_str)
                    if skin_id == 0:
                        log.info("[INJECT] Base skin detected (skinId=0) - injection skipped")
                        report_issue(
                            "INJECTION_SKIPPED_BASE_SKIN",
                            "info",
                            "Injection skipped (base skin selected).",
                            details={"skin": skin_name, "skin_id": 0},
                        )
                        return False
                    if champion_id and skin_id == champion_id * 1000:
                        log.info(f"[INJECT] Base skin detected (skinId={skin_id} for champion {champion_id}) - injection skipped")
                        report_issue(
                            "INJECTION_SKIPPED_BASE_SKIN",
                            "info",
                            "Injection skipped (base skin selected).",
                            details={"skin": skin_name, "skin_id": skin_id, "champion_id": champion_id},
                        )
                        return False
            except (ValueError, IndexError):
                pass  # Not a numeric skin ID, continue with normal injection

        classic = is_classic_game_mode(getattr(self.shared_state, "current_game_mode", None))

        def inject(extra_mods_callback):
            return self.injector.inject_skin(
                skin_name,
                stop_callback=stop_callback,
                chroma_id=chroma_id,
                champion_name=champion_name,
                champion_id=champion_id,
                extra_mods_callback=extra_mods_callback,
                classic=classic,
            )

        success = self._run_injection(skin_name, inject)
        if success:
            self.last_skin_name = skin_name
        return success

    def inject_party_skins_only(self, stop_callback=None) -> bool:
        """Inject only party members' skins (our own champion keeps its default skin)"""
        def inject(extra_mods_callback):
            if not extra_mods_callback:
                log.info("[INJECT] No party skins to inject")
                return False
            return self.injector.inject_extra_mods(
                extra_mods_callback,
                stop_callback=stop_callback,
            )

        return self._run_injection(PARTY_SKINS_LABEL, inject)

    def _run_injection(self, label: str, inject) -> bool:
        """Run one injection under the injection lock

        Args:
            label: What is injected (for logs and issue reports)
            inject: callback(extra_mods_callback) -> bool doing the injection;
                extra_mods_callback adds party member skins (None without party)
        """
        self._ensure_initialized()
        self.refresh_injection_threshold()

        # Don't attempt injection if system isn't properly initialized
        if not self._initialized or self.injector is None or self.injector.game_dir is None:
            log.error("[INJECT] Cannot inject - League game directory not found")
            log.error("[INJECT] Please ensure League Client is running or manually set the path in config.ini")
            return False

        # Check if injection already in progress
        if self._injection_in_progress:
            log.warning(f"[INJECT] Injection already in progress - skipping request for: {label}")
            return False

        # Try to acquire lock with timeout to prevent indefinite blocking
        lock_acquired = self.injection_lock.acquire(timeout=INJECTION_LOCK_TIMEOUT_S)
        if not lock_acquired:
            log.warning(f"[INJECT] Could not acquire injection lock - another injection in progress")
            report_issue(
                "INJECTION_LOCK_TIMEOUT",
                "warning",
                "Injection skipped (another injection was still running).",
                details={"lock_timeout_s": f"{INJECTION_LOCK_TIMEOUT_S:.1f}", "skin": label},
                hint="Try again in a few seconds.",
            )
            return False

        try:
            self._injection_in_progress = True
            log.debug(f"[INJECT] Injection started - lock acquired for: {label}")

            current_time = time.time()
            elapsed = current_time - self.last_injection_time
            if self.last_injection_time and elapsed < self.injection_threshold:
                remaining = self.injection_threshold - elapsed
                log.debug(f"[INJECT] Skipping immediate injection for '{label}' (cooldown {remaining:.2f}s remaining)")
                report_issue(
                    "INJECTION_SKIPPED_COOLDOWN",
                    "info",
                    "Injection skipped (cooldown still active).",
                    details={
                        "remaining_s": f"{remaining:.2f}",
                        "threshold_s": f"{self.injection_threshold:.2f}",
                        "skin": label,
                    },
                    hint="Wait a bit, or lower the Injection Cooldown/Threshold in Settings.",
                )
                return False

            # Disconnect from UIA window when injection happens
            # (launcher closes when game starts, so the window is gone)
            if self.shared_state and self.shared_state.ui_skin_thread:
                try:
                    self.shared_state.ui_skin_thread.force_disconnect()
                except Exception as e:
                    log.debug(f"[INJECT] Failed to disconnect UIA: {e}")

            # Build optional callback to add party member skins to injection
            extra_mods_callback = None
            if self.shared_state:
                party_manager = getattr(self.shared_state, "party_manager", None)
                if party_manager and getattr(party_manager, "enabled", False):
                    try:
                        from party.integration.injection_hook import PartyInjectionHook
                        party_hook = PartyInjectionHook(
                            party_manager, self.shared_state, self
                        )
                        if party_hook.is_enabled():
                            extra_mods_callback = lambda inj: party_hook.prepare_party_mods(inj)
                    except Exception as e:
                        log.debug(f"[INJECT] Party injection hook not used: {e}")

            success = inject(extra_mods_callback)
            if success:
                self.last_injection_time = current_time

            return success
        finally:
            self._injection_in_progress = False
            self.injection_lock.release()
            log.debug(f"[INJECT] Injection completed - lock released")

    def inject_skin_for_testing(self, skin_name: str) -> bool:
        """Inject a skin for testing purposes"""
        if not skin_name:
            return False

        self._ensure_initialized()
        self.refresh_injection_threshold()

        # Don't attempt injection if system isn't properly initialized
        if not self._initialized or self.injector is None or self.injector.game_dir is None:
            log.error("[INJECT] Cannot inject - League game directory not found")
            return False

        with self.injection_lock:
            current_time = time.time()
            elapsed = current_time - self.last_injection_time
            if self.last_injection_time and elapsed < self.injection_threshold:
                remaining = self.injection_threshold - elapsed
                log.debug(f"[INJECT] Skipping testing injection for '{skin_name}' (cooldown {remaining:.2f}s remaining)")
                return False

            success = self.injector.inject_skin(skin_name)

            if success:
                self.last_skin_name = skin_name
                self.last_injection_time = current_time
                log.info(f"[INJECT] Test injection successful for: {skin_name}")
            return success

    def clean_system(self) -> bool:
        """Clean the injection system"""
        if not self._initialized:
            return True  # Nothing to clean if not initialized

        with self.injection_lock:
            return self.injector.clean_system()

    def initialize_when_ready(self):
        """Initialize the injection system when the app is ready (skins downloaded)"""
        if not self._initialized:
            log.info("[INJECT] App ready - initializing injection system in background...")
            # Initialize in a separate thread to avoid blocking
            def init_thread():
                try:
                    self._ensure_initialized()
                    log.info("[INJECT] Background initialization completed - injection system ready")
                except Exception as e:
                    log.error(f"[INJECT] Background initialization failed: {e}")

            threading.Thread(target=init_thread, daemon=True).start()

    @property
    def last_injected_skin(self) -> Optional[str]:
        """Get the last successfully injected skin"""
        return self.last_skin_name

    def stop_injection(self):
        """The injection is over (the game ended): take the skin out of the game's files"""
        if not self._initialized:
            return
        try:
            self.injector.stop_injection()
        except Exception as e:
            log.warning(f"[INJECT] Failed to stop injection: {e}")

    def watch_game_exit(self):
        """The game started: its files are restored the moment its process
        exits, whatever ends it (its end, a crash, Alt+F4)"""
        if not self._initialized:
            return
        try:
            self.injector.watch_game_exit()
        except Exception as e:  # noqa: BLE001 - the next lobby restores them then
            log.warning(f"[INJECT] Could not watch the game for its exit: {e}")

    def restore_loaded_game(self):
        """The game finished loading: put its own DATA/FINAL folder back while
        it runs, so Riot Vanguard's in-match file check sees the game's own files."""
        if not self._initialized:
            return
        try:
            self.injector.restore_loaded_game()
        except Exception as e:  # noqa: BLE001 - the exit restore still takes them out
            log.warning(f"[INJECT] Could not restore the game's files while it runs: {e}")

    def restore_game_files(self):
        """Take any applied skin back out of the game's files, on a background
        thread (for ChampSelect cleanup: a new queue, back to the lobby)"""
        if not self._initialized:
            return

        # Prevent duplicate cleanup calls from running simultaneously
        if self._cleanup_in_progress:
            log.debug("[INJECT] Cleanup already in progress - skipping duplicate call")
            return

        if not self._cleanup_lock.acquire(blocking=False):
            log.debug("[INJECT] Could not acquire cleanup lock - another cleanup in progress")
            return

        self._cleanup_in_progress = True
        self._cleanup_lock.release()

        def cleanup_thread():
            try:
                self.injector.restore_game_files()
            except Exception as e:
                log.warning(f"[INJECT] Cleanup thread failed: {e}")
            finally:
                with self._cleanup_lock:
                    self._cleanup_in_progress = False

        cleanup = threading.Thread(target=cleanup_thread, daemon=True, name="CleanupThread")
        cleanup.start()

    def stop_injection_by_user(self):
        """Stop the injection so the game can start without mods"""
        if not self._initialized:
            return
        try:
            self.injector.stop_injection()
            log.info("[INJECT] Injection stopped by the user")
        except Exception as e:
            log.warning(f"[INJECT] Failed to stop injection: {e}")

    def shutdown(self):
        """Release the backend (for application shutdown)"""
        if not self._initialized:
            return

        try:
            self.injector.shutdown()
        except Exception as e:
            log.warning(f"[INJECT] Failed to release the backend: {e}")

    def _get_injection_dir(self) -> Path:
        """Get the injection directory path (works in both frozen and development environments)"""
        if getattr(sys, 'frozen', False):
            if hasattr(sys, '_MEIPASS'):
                base_path = Path(sys._MEIPASS)
                injection_dir = base_path / "injection"
            else:
                base_dir = Path(sys.executable).parent
                possible_injection_dirs = [
                    base_dir / "injection",
                    base_dir / "_internal" / "injection",
                ]

                injection_dir = None
                for dir_path in possible_injection_dirs:
                    if dir_path.exists():
                        injection_dir = dir_path
                        break

                if not injection_dir:
                    injection_dir = possible_injection_dirs[0]
        else:
            injection_dir = Path(__file__).parent.parent

        return injection_dir
