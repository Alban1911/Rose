#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Swiftplay Handler
Handles Swiftplay mode detection and injection
"""

import logging
import threading
import time
from typing import Optional

from injection.game.game_monitor import make_game_ended_callback
from lcu import LCU
from lcu.core.lockfile import SWIFTPLAY_MODES, SWIFTPLAY_QUEUE_IDS
from state import SharedState
from threads.handlers.injection_trigger import InjectionTrigger
from utils.core.historic import clear_historic_entry, get_historic_skin_for_champion, write_historic_entry
from utils.core.logging import get_logger, log_action

log = get_logger()


class SwiftplayHandler:
    """Handles Swiftplay mode detection and injection"""
    
    def __init__(
        self,
        lcu: LCU,
        state: SharedState,
        injection_manager=None,
        skin_scraper=None,
    ):
        """Initialize Swiftplay handler
        
        Args:
            lcu: LCU client instance
            state: Shared application state
            injection_manager: Injection manager instance
            skin_scraper: Skin scraper instance
        """
        self.lcu = lcu
        self.state = state
        self.injection_manager = injection_manager
        self.skin_scraper = skin_scraper
        
        # Swiftplay injection tracking
        self._injection_triggered = False
        self._injection_done = False  # Set True after the injection completes successfully
        self._last_matchmaking_state = None
        self._swiftplay_champ_check_interval = 0.5
        self._last_swiftplay_champ_check = 0.0
        self._apply_lock = threading.Lock()
        self._last_detect_result: tuple[Optional[str], Optional[int]] = (None, None)
        self._last_sync_active_ids: Optional[frozenset] = None
        self._last_prepared_tracking: dict = {}  # picks whose archives were linked
        self._user_changed_since_inject: set = set()  # champion IDs explicitly changed by user after last injection
        # Champions the user set to a non-default skin this lobby session: their
        # choice wins over the saved (historic) skin, like in champ select
        self._historic_declined: set = set()
    
    def detect_swiftplay_in_lobby(self) -> tuple[Optional[str], Optional[int]]:
        """Detect lobby game mode using multiple API endpoints."""
        try:
            game_mode = None
            queue_id = None

            # Check gameflow session first
            session = self.lcu.get("/lol-gameflow/v1/session")

            if session and isinstance(session, dict):
                game_data = session.get("gameData", {})
                if "queue" in game_data:
                    queue = game_data.get("queue", {})
                    game_mode = queue.get("gameMode") or game_mode
                    queue_id = queue.get("queueId") or queue_id

            # Check lobby endpoints for Swiftplay indicators
            lobby_endpoints = [
                "/lol-lobby/v2/lobby",
                "/lol-lobby/v2/lobby/matchmaking/search-state",
                "/lol-lobby/v1/parties/me"
            ]

            for endpoint in lobby_endpoints:
                try:
                    data = self.lcu.get(endpoint)
                    if data and isinstance(data, dict):
                        # Check top-level gameMode
                        if "gameMode" in data and isinstance(data.get("gameMode"), str):
                            mode_value = data.get("gameMode")
                            if mode_value.upper() in SWIFTPLAY_MODES:
                                game_mode = mode_value

                        # Check top-level queueId
                        if "queueId" in data:
                            endpoint_queue = data.get("queueId")
                            if endpoint_queue is not None:
                                queue_id = endpoint_queue

                        # Check nested gameConfig (where queueId actually lives in /lol-lobby/v2/lobby)
                        game_config = data.get("gameConfig", {})
                        if isinstance(game_config, dict):
                            if "gameMode" in game_config and isinstance(game_config.get("gameMode"), str):
                                mode_value = game_config.get("gameMode")
                                if mode_value.upper() in SWIFTPLAY_MODES:
                                    game_mode = mode_value
                            if "queueId" in game_config:
                                config_queue = game_config.get("queueId")
                                if config_queue is not None:
                                    queue_id = config_queue

                except Exception as e:
                    log.debug(f"[phase] Error checking {endpoint}: {e}")
                    continue

            # Swiftplay/Quickplay queue ID fallback when game_mode is None/unknown/CLASSIC
            if queue_id in SWIFTPLAY_QUEUE_IDS and (not game_mode or game_mode.upper() not in SWIFTPLAY_MODES):
                game_mode = "SWIFTPLAY"

            result = (game_mode, queue_id)
            if result != self._last_detect_result:
                log.debug(f"[phase] detect_swiftplay result: mode={game_mode}, queue={queue_id}")
                self._last_detect_result = result
            return game_mode, queue_id

        except Exception as e:
            log.debug(f"[phase] Error in Swiftplay detection: {e}")
            return None, None
    
    def handle_swiftplay_lobby(self, detected_mode: Optional[str] = None, detected_queue: Optional[int] = None):
        """Handle Swiftplay lobby - trigger early skin detection and UI

        Args:
            detected_mode: Game mode already detected by the caller (avoids redundant API calls)
            detected_queue: Queue ID already detected by the caller
        """
        try:
            # Use pre-detected values or fall back to API lookup
            game_mode = detected_mode
            map_id = None

            if not game_mode:
                self.lcu.refresh_if_needed()
                if not self.lcu.ok:
                    log.warning("[phase] LCU not connected - cannot handle Swiftplay lobby")
                    return

                session = self.lcu.get("/lol-gameflow/v1/session")
                if session and isinstance(session, dict):
                    game_data = session.get("gameData", {})
                    if "queue" in game_data:
                        queue = game_data.get("queue", {})
                        game_mode = queue.get("gameMode")
                        map_id = queue.get("mapId")

            # Store in shared state
            self.state.current_game_mode = game_mode
            self.state.current_map_id = map_id
            self.state.is_swiftplay_mode = True
            self._last_swiftplay_champ_check = 0.0

            # Ensure UIA thread can reconnect for Swiftplay lobby monitoring
            ui_thread = getattr(self.state, "ui_skin_thread", None)
            if ui_thread is not None and hasattr(ui_thread, "_injection_disconnect_active"):
                ui_thread._injection_disconnect_active = False
                if hasattr(ui_thread, "stop_event") and getattr(ui_thread, "stop_event"):
                    try:
                        ui_thread.stop_event.clear()
                    except Exception:
                        pass
            
            log.info(f"[phase] Swiftplay lobby - Game mode: {game_mode}, Map ID: {map_id}")
            
            # Check for champion selection in lobby
            self._check_swiftplay_champion_selection()
            
            # Clean up any existing ClickCatchers for Swiftplay mode
            self._cleanup_click_catchers_for_swiftplay()
            
            # Initialize UI for Swiftplay mode
            try:
                from ui.core.user_interface import get_user_interface
                user_interface = get_user_interface(self.state, self.skin_scraper)
                if not user_interface.is_ui_initialized():
                    log.info("[phase] Initializing UI components for Swiftplay mode")
                    user_interface._pending_ui_initialization = True
            except Exception as e:
                log.warning(f"[phase] Failed to initialize UI for Swiftplay: {e}")
            
            # Start matchmaking monitoring
            self._start_swiftplay_matchmaking_monitoring()
            
        except Exception as e:
            log.warning(f"[phase] Error handling Swiftplay lobby: {e}")
    
    def _check_swiftplay_champion_selection(self):
        """Check for champion selection in Swiftplay lobby"""
        try:
            champion_selection = self.lcu.get_swiftplay_champion_selection()
            if champion_selection:
                log.info(f"[phase] Swiftplay champion selection found: {champion_selection}")
                self._process_swiftplay_champion_selection(champion_selection)
            else:
                log.debug("[phase] No champion selection found in Swiftplay lobby yet")
        except Exception as e:
            log.warning(f"[phase] Error checking Swiftplay champion selection: {e}")
    
    def _process_swiftplay_champion_selection(self, champion_selection: dict):
        """Process champion selection data from Swiftplay lobby"""
        try:
            champion_id = champion_selection.get("championId")
            skin_id = champion_selection.get("skinId")
            
            if champion_id:
                log.info(f"[phase] Swiftplay champion selected: {champion_id}")
                self.state.locked_champ_id = champion_id
                self.state.locked_champ_timestamp = time.time()
                self.state.own_champion_locked = True
                
                # Trigger skin scraping
                if self.skin_scraper:
                    self.skin_scraper.scrape_champion_skins(champion_id)
                
                # If skin is also selected, update the state
                if skin_id:
                    log.info(f"[phase] Swiftplay skin selected: {skin_id}")
                    self.state.selected_skin_id = skin_id
        except Exception as e:
            log.warning(f"[phase] Error processing Swiftplay champion selection: {e}")
    
    def _cleanup_click_catchers_for_swiftplay(self):
        """Legacy method - no-op for compatibility."""
        pass
    
    def _start_swiftplay_matchmaking_monitoring(self):
        """Start monitoring matchmaking state for injection triggering"""
        try:
            log.info(f"[phase] Starting Swiftplay matchmaking monitoring (injection_done={self._injection_done}, injection_triggered={self._injection_triggered})")
            self._last_matchmaking_state = None
            self._injection_triggered = False
        except Exception as e:
            log.warning(f"[phase] Error starting Swiftplay matchmaking monitoring: {e}")
    
    def monitor_swiftplay_matchmaking(self):
        """Monitor matchmaking state and trigger injection when matchmaking starts"""
        try:
            if not self.lcu.ok or not self.injection_manager:
                return
            
            # Get current matchmaking state
            matchmaking_data = self.lcu.get("/lol-lobby/v2/lobby/matchmaking/search-state")
            if not matchmaking_data or not isinstance(matchmaking_data, dict):
                return
            
            current_state = matchmaking_data.get("searchState")
            if current_state != self._last_matchmaking_state:
                log.debug(f"[phase] Swiftplay matchmaking state changed: {self._last_matchmaking_state} → {current_state}")
                self._last_matchmaking_state = current_state
                
                # Check if matchmaking has started
                if current_state == "Searching" and not self._injection_triggered:
                    hover_at = getattr(self.state, "_find_match_hover_at", None)
                    if hover_at:
                        delta_ms = (time.perf_counter() - hover_at) * 1000
                        log.info(f"[phase] Hover → Queue delay: {delta_ms:.0f}ms")
                        self.state._find_match_hover_at = None
                    log.info("[phase] Swiftplay matchmaking started - triggering injection system")
                    self.trigger_swiftplay_injection()
                elif current_state == "Invalid":
                    self.discard_swiftplay_preparation()
        except Exception as e:
            log.debug(f"[phase] Error monitoring Swiftplay matchmaking: {e}")
    
    def poll_swiftplay_champion_selection(self):
        """Periodically poll Swiftplay champion selection and detect swaps."""
        now = time.time()
        if (now - self._last_swiftplay_champ_check) < self._swiftplay_champ_check_interval:
            return

        self._last_swiftplay_champ_check = now

        # Always check for champion swaps to keep tracking dict clean
        self._sync_tracking_with_lobby()

        # Skip champion lock polling if we already recorded one
        if self.state.own_champion_locked and self.state.locked_champ_id:
            return

        try:
            champion_selection = self.lcu.get_swiftplay_champion_selection()
            if champion_selection:
                self._process_swiftplay_champion_selection(champion_selection)
        except Exception as e:
            log.debug(f"[phase] Error polling Swiftplay champion selection: {e}")

    def _sync_tracking_with_lobby(self):
        """Remove tracked skins for champions no longer in lobby slots."""
        if not self.state.swiftplay_skin_tracking:
            return

        try:
            active_ids = self._get_active_lobby_champion_ids()
            if not active_ids:
                return

            with self.state.swiftplay_lock:
                self._last_sync_active_ids = frozenset(active_ids)
                stale = set(self.state.swiftplay_skin_tracking) - active_ids
                if stale:
                    for cid in stale:
                        self.state.swiftplay_skin_tracking.pop(cid, None)
                    log.info(f"[phase] Champion swap detected - removed {stale} from skin tracking")
        except Exception as e:
            log.debug(f"[phase] Error syncing tracking with lobby: {e}")
    
    def mark_champion_changed(self, champion_id: int, skin_id: Optional[int] = None):
        """Mark a champion as explicitly changed by the user since last injection."""
        self._user_changed_since_inject.add(champion_id)
        if skin_id is not None and skin_id != champion_id * 1000:
            self._historic_declined.add(champion_id)

    def _apply_historic_skins(self, active_ids: Optional[set]) -> None:
        """Give champions left on their default skin their saved (historic) skin.

        Like Historic mode in champ select: it applies while the lobby shows
        the default skin, and a champion the user set to another skin this
        session keeps that choice. Caller holds swiftplay_lock.
        """
        tracking = self.state.swiftplay_skin_tracking
        for champion_id in active_ids or ():
            if champion_id in self._historic_declined:
                continue
            current = tracking.get(champion_id)
            if current is not None and current != champion_id * 1000:
                continue
            try:
                saved = int(get_historic_skin_for_champion(champion_id))
            except (TypeError, ValueError):
                continue  # no entry, or a custom mod path (not injected here)
            if saved != current:
                tracking[champion_id] = saved
                log.info(f"[HISTORIC] Swiftplay: using saved skin {saved} for champion {champion_id}")

    def _forget_declined_historic_skins(self, tracking: dict) -> None:
        """A champion the user set back to its default skin is queued with it:
        forget its saved skin, as champ select does when the default skin is played."""
        for champion_id in self._historic_declined:
            if tracking.get(champion_id) == champion_id * 1000:
                clear_historic_entry(champion_id)

    def _remember_injected_skins(self, tracking: dict) -> None:
        """Save the skins this game used, like champ select does for Historic mode."""
        for champion_id, skin_id in tracking.items():
            try:
                champion_id, skin_id = int(champion_id), int(skin_id)
            except (TypeError, ValueError):
                continue
            if skin_id != champion_id * 1000:
                write_historic_entry(champion_id, skin_id)
                log.info(f"[HISTORIC] Stored last injected ID {skin_id} for champion {champion_id} (Swiftplay)")

    def force_base_skins_if_needed(self):
        """Force base skins for all tracked champions.

        Called directly from the message handler when the user hovers
        the Find-Match button, so the PUT happens while the lobby is
        still editable.
        """
        # Saved skins count too: an unowned one needs the base skin in the client
        active_ids = self._get_active_lobby_champion_ids()
        with self.state.swiftplay_lock:
            self._apply_historic_skins(active_ids or self._last_sync_active_ids)
            tracking = dict(self.state.swiftplay_skin_tracking)
        if not tracking:
            log.debug("[phase] force_base_skins: no tracked skins, nothing to force")
            return

        try:
            owned = getattr(self.state, "owned_skin_ids", None) or set()
            log.info(f"[phase] force_base_skins: {len(tracking)} champion(s) tracked, {len(owned)} owned skins")
            self.lcu.force_swiftplay_base_skins(tracking, owned)
        except Exception as e:
            log.warning(f"[phase] Error forcing base skins: {e}")

    def _take_skins_out(self) -> None:
        """The Swiftplay game is over or canceled: the game's files get their own bytes back."""
        if self.injection_manager:
            self.injection_manager.restore_game_files()

    def discard_swiftplay_preparation(self) -> None:
        """Forget a canceled queue's prepared files while keeping the user's picks."""
        self._take_skins_out()
        with self.state.swiftplay_lock:
            self.state.swiftplay_extracted_mods.clear()
            self._injection_triggered = False
            self._last_sync_active_ids = None

    def cleanup_swiftplay_exit(self):
        """Clear Swiftplay-specific state when leaving the lobby."""
        self._take_skins_out()
        with self.state.swiftplay_lock:
            try:
                log.info("[phase] Clearing Swiftplay skin tracking - leaving Swiftplay mode")

                try:
                    self.state.swiftplay_skin_tracking.clear()
                except Exception:
                    self.state.swiftplay_skin_tracking = {}

                # Always clear extracted mods on cleanup - if cleanup is called, the
                # Swiftplay session is over and any leftover mods are orphaned.
                try:
                    self.state.swiftplay_extracted_mods.clear()
                except Exception:
                    self.state.swiftplay_extracted_mods = []

                # Reset UI-related shared state
                self.state.ui_skin_id = None
                self.state.ui_last_text = None
                self.state.ui_last_text_champion_id = None
                self.state.ui_last_text_generation = -1
                self.state.ui_last_text_timestamp = 0.0
                self.state.last_hovered_skin_id = None
                self.state.last_hovered_skin_key = None

                # Reset champion lock state
                self.state.own_champion_locked = False
                self.state.locked_champ_id = None
                self.state.locked_champ_timestamp = 0.0

                # Stop detection and clear its caches
                ui_thread = getattr(self.state, "ui_skin_thread", None)
                if ui_thread is not None:
                    try:
                        ui_thread.clear_cache()
                    except Exception as e:
                        log.debug(f"[phase] Failed to clear cache after Swiftplay exit: {e}")

                    try:
                        connection = getattr(ui_thread, "connection", None)
                        if connection and hasattr(connection, "is_connected") and connection.is_connected():
                            connection.disconnect()
                    except Exception as e:
                        log.debug(f"[phase] Failed to disconnect after Swiftplay exit: {e}")

                    ui_thread.detection_available = False
                    ui_thread.detection_attempts = 0
                    if hasattr(ui_thread, "stop_event"):
                        try:
                            ui_thread.stop_event.clear()
                        except Exception:
                            pass
                    if hasattr(ui_thread, "_injection_disconnect_active"):
                        ui_thread._injection_disconnect_active = False
                    if hasattr(ui_thread, "_last_phase"):
                        ui_thread._last_phase = None

                # Reset matchmaking helpers
                self._last_matchmaking_state = None
                self._injection_triggered = False
                self._injection_done = False
                self._last_swiftplay_champ_check = 0.0
                self._last_detect_result = (None, None)
                self._last_sync_active_ids = None
                self._last_prepared_tracking = {}
                self._user_changed_since_inject = set()
                self._historic_declined = set()

                # Ensure Swiftplay flag and queue ID are cleared
                self.state.is_swiftplay_mode = False
                self.state.current_queue_id = None

            except Exception as e:
                log.warning(f"[phase] Error while cleaning up Swiftplay state: {e}")
    
    def _get_active_lobby_champion_ids(self) -> Optional[set]:
        """Return the set of champion IDs currently in the player's lobby slots.

        Returns None if the data cannot be retrieved (caller should fall back
        to injecting everything in the tracking dict).
        """
        try:
            dual = self.lcu.get_swiftplay_dual_champion_selection()
            if not dual or not dual.get("champions"):
                return None
            ids = set()
            for champ in dual["champions"]:
                cid = champ.get("championId")
                if cid and int(cid) > 0:
                    ids.add(int(cid))
            return ids if ids else None
        except Exception as e:
            log.debug(f"[phase] Failed to get active lobby champion IDs: {e}")
            return None

    def _has_selected_category_mods(self) -> bool:
        """Whether a map, font, announcer or other mod is currently picked,
        regardless of whether any champion has a tracked skin."""
        if any(getattr(self.state, attr, None) for attr in
               ("selected_map_mod", "selected_font_mod", "selected_announcer_mod", "selected_other_mod")):
            return True
        return bool(getattr(self.state, "selected_other_mods", None))

    def _extract_category_mod_folders(self) -> tuple[list, list]:
        """Re-extract the selected map/font/announcer/other mods into the mods
        directory, the same way the normal champ select path does
        (InjectionTrigger._run_mod_injection). Swiftplay has no custom skin
        wheel of its own, so these are the category mods picked earlier in
        champ select, still held in shared state.

        Returns (folder_names, display_names), both empty when none is picked
        or none can be re-extracted (deleted, or needing a refresh).
        """
        injector = self.injection_manager.injector
        mod_storage = InjectionTrigger._lazy_mod_storage()

        def needs_refresh(source) -> bool:
            path = getattr(source, "path", None)
            try:
                return path is not None and injector.backend.needs_refresh(path) is True
            except Exception:  # noqa: BLE001 - applied on a doubt
                return False

        def re_extract(mod_dict, mod_type_name):
            mod = InjectionTrigger._current_source(mod_dict, mod_storage) if mod_dict else None
            if mod is None:
                return None
            if needs_refresh(mod):
                log.warning(f"[phase] {mod_type_name} mod {mod_dict.get('mod_name') or ''} needs a "
                            "refresh for this game version: not applied")
                return None
            try:
                folder = mod.put(injector.mods_dir)
                if folder is None:
                    log.info(f"[phase] {mod_type_name} mod not available (deleted), ignoring: "
                             f"{mod_dict.get('relative_path')}")
                return folder
            except Exception as e:
                log.error(f"[phase] Error re-extracting {mod_type_name} mod: {e}")
                return None

        folder_names, display_names = [], []
        for mod_type_name, attr in (
            ("Map", "selected_map_mod"),
            ("Font", "selected_font_mod"),
            ("Announcer", "selected_announcer_mod"),
        ):
            picked = getattr(self.state, attr, None)
            if not picked:
                continue
            folder = re_extract(picked, mod_type_name)
            if folder:
                folder_names.append(folder)
                display_names.append(picked.get("mod_name", mod_type_name))

        selected_other_mods = getattr(self.state, "selected_other_mods", None)
        if not selected_other_mods:
            selected_other_mod = getattr(self.state, "selected_other_mod", None)
            if selected_other_mod:
                selected_other_mods = [selected_other_mod]
        for picked in selected_other_mods or []:
            folder = re_extract(picked, "Other")
            if folder:
                folder_names.append(folder)
                display_names.append(picked.get("mod_name", "Other"))

        return folder_names, display_names

    def trigger_swiftplay_injection(self):
        """Trigger injection system for Swiftplay mode with all tracked skins"""
        with self.state.swiftplay_lock:
            try:
                if self._injection_triggered or self._apply_lock.locked():
                    return
                self.state.swiftplay_extracted_mods.clear()
                log.info("[phase] Swiftplay matchmaking detected - triggering injection for all tracked skins")
                log.info(f"[phase] Skin tracking dictionary: {self.state.swiftplay_skin_tracking}")

                # Restore previously injected skins for champions that still have
                # a base skin in tracking (e.g. after force_base_skins reset the UI
                # and the skin processor picked up the base skin).
                # Skip champions the user explicitly browsed since last injection.
                if self._last_prepared_tracking:
                    for cid, prev_skin in self._last_prepared_tracking.items():
                        if cid in self._user_changed_since_inject:
                            continue
                        current = self.state.swiftplay_skin_tracking.get(cid)
                        if current is not None and current == int(cid) * 1000 and prev_skin != current:
                            log.info(f"[phase] Restoring previous skin for champion {cid}: {current} → {prev_skin}")
                            self.state.swiftplay_skin_tracking[cid] = prev_skin

                # The lobby endpoint can disappear at ChampSelect. Use the last
                # observed slots only when a fresh read is unavailable.
                active_champion_ids = self._get_active_lobby_champion_ids() or self._last_sync_active_ids
                self._apply_historic_skins(active_champion_ids)

                has_category_mods = self._has_selected_category_mods()

                if not self.state.swiftplay_skin_tracking and not has_category_mods:
                    log.warning("[phase] No tracked skins - cannot trigger injection")
                    return

                # Filter tracking dict to only include champions currently in lobby slots
                if active_champion_ids:
                    stale = set(self.state.swiftplay_skin_tracking) - active_champion_ids
                    if stale:
                        # Remove stale entries in-place to avoid replacing the dict reference
                        for stale_cid in stale:
                            self.state.swiftplay_skin_tracking.pop(stale_cid, None)
                        log.info(f"[phase] Pruned {len(stale)} stale champion(s) from tracking: {stale}")
                    filtered_tracking = dict(self.state.swiftplay_skin_tracking)
                else:
                    log.debug("[phase] Could not determine active lobby champions - injecting all tracked skins")
                    filtered_tracking = dict(self.state.swiftplay_skin_tracking)
                self._forget_declined_historic_skins(filtered_tracking)

                if not filtered_tracking and not has_category_mods:
                    log.warning("[phase] No tracked skins for active champions - cannot trigger injection")
                    return

                total_skins = len(filtered_tracking)
                log.info(f"[phase] Will inject {total_skins} skin(s) from tracking dictionary")

                from utils.core.utilities import is_base_skin

                chroma_id_map = self.skin_scraper.cache.chroma_id_map if self.skin_scraper and self.skin_scraper.cache else None

                if not self.injection_manager:
                    log.error("[phase] Injection manager not available")
                    return

                self.injection_manager._ensure_initialized()

                if not self.injection_manager.injector:
                    log.error("[phase] Injector not initialized")
                    return

                # Clean mods directory
                self.injection_manager.injector._clean_mods_dir()

                # Extract all skin ZIPs to mods directory
                extracted_mods = []
                prepared_tracking = {}
                for champion_id, skin_id in filtered_tracking.items():
                    try:
                        is_base = is_base_skin(skin_id, chroma_id_map)
                        if is_base:
                            injection_name = f"skin_{skin_id}"
                            chroma_id_param = None
                        else:
                            injection_name = f"chroma_{skin_id}"
                            chroma_id_param = skin_id

                        zip_path = self.injection_manager.injector._resolve_zip(
                            injection_name,
                            chroma_id=chroma_id_param,
                            skin_name=injection_name,
                            champion_name=None,
                            champion_id=champion_id
                        )

                        if not zip_path or not zip_path.exists():
                            log.warning(f"[phase] Skin ZIP not found: {injection_name}")
                            continue

                        mod_folder = self.injection_manager.injector._link_archive(zip_path)
                        if mod_folder:
                            extracted_mods.append(mod_folder.name)
                            prepared_tracking[champion_id] = skin_id
                            log.info(f"[phase] Linked {injection_name} into the mods directory")
                    except Exception as e:
                        log.error(f"[phase] Error extracting skin {skin_id}: {e}")
                        import traceback
                        log.debug(f"[phase] Traceback: {traceback.format_exc()}")

                # Category mods (map, font, announcer, other) are picked once
                # in champ select and apply to every game the same way, skins
                # included or not - re-extract them here too, as the normal
                # (non-Swiftplay) injection path does.
                category_folders, category_names = ([], [])
                if has_category_mods:
                    category_folders, category_names = self._extract_category_mod_folders()
                    extracted_mods.extend(category_folders)

                if not extracted_mods:
                    log.warning("[phase] No mods extracted - cannot inject")
                    return

                # Store extracted mods for later injection
                self.state.swiftplay_extracted_mods = extracted_mods
                # New mods need a new injection, even if the last game's flag is stale
                self._injection_done = False
                self._last_prepared_tracking = prepared_tracking
                self._injection_triggered = True
                self._user_changed_since_inject.clear()
                if category_names:
                    log.info(f"[phase] Extracted {len(extracted_mods)} mod(s) - will inject on GameStart: "
                             f"{', '.join(extracted_mods)} (category mods: {', '.join(category_names)})")
                else:
                    log.info(f"[phase] Extracted {len(extracted_mods)} skin(s) - will inject on GameStart: "
                             f"{', '.join(extracted_mods)}")

            except Exception as e:
                log.warning(f"[phase] Error extracting Swiftplay skins: {e}")
                import traceback
                log.debug(f"[phase] Traceback: {traceback.format_exc()}")
    
    def run_swiftplay_injection(self):
        """Run the injection for Swiftplay mode with previously extracted mods"""
        with self._apply_lock:
            try:
                # Atomically snapshot and clear the mods list so no other thread
                # can attempt injection with the same mods concurrently.
                with self.state.swiftplay_lock:
                    if self._injection_done:
                        log.debug("[phase] Injection already completed - skipping duplicate call")
                        return
                    if not self.state.swiftplay_extracted_mods:
                        log.debug("[phase] No extracted mods available for injection")
                        return
                    extracted_mods = list(self.state.swiftplay_extracted_mods)
                    prepared_tracking = self._last_prepared_tracking.copy()
                    self.state.swiftplay_extracted_mods.clear()

                if not self.injection_manager:
                    log.error("[phase] Injection manager not available")
                    return

                self.injection_manager._ensure_initialized()

                if not self.injection_manager.injector:
                    log.error("[phase] Injector not initialized")
                    return

                log.info(f"[phase] Applying injection for {len(extracted_mods)} mod(s): {', '.join(extracted_mods)}")

                try:
                    result = self.injection_manager.injector._apply(
                        extracted_mods,
                        timeout=60,
                        stop_callback=make_game_ended_callback(self.state),
                    )

                    if result == 0:
                        log.info(f"[phase] Successfully injected {len(extracted_mods)} skin(s) for Swiftplay")
                        self._injection_done = True
                        self._remember_injected_skins(prepared_tracking)
                    else:
                        log.warning(f"[phase] Injection completed with non-zero exit code: {result}")
                except Exception as e:
                    log.error(f"[phase] Error during Swiftplay injection: {e}")
                    import traceback
                    log.debug(f"[phase] Traceback: {traceback.format_exc()}")

            except Exception as e:
                log.warning(f"[phase] Error running Swiftplay injection: {e}")
                import traceback
                log.debug(f"[phase] Traceback: {traceback.format_exc()}")

