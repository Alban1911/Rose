#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Phase Handler
Handles phase-specific logic and UI management
"""

import logging
from lcu import LCU
from lcu.core.lockfile import SWIFTPLAY_QUEUE_IDS
from state import SharedState
from ui.chroma.selector import get_chroma_selector
from utils.core.logging import get_logger, log_action

log = get_logger()

_SWIFTPLAY_ACTIVE_PHASES = {"Matchmaking", "ReadyCheck", "ChampSelect", "FINALIZATION", "GameStart"}


# The phases in which the game process runs, and those the client is in once
# the game was left: ended, or closed (it then offers to reconnect)
_GAME_RUNS_PHASES = ("GameStart", "InProgress")
_GAME_LEFT_PHASES = ("WaitingForStats", "PreEndOfGame", "EndOfGame", "Reconnect")

class PhaseHandler:
    
    def __init__(
        self,
        lcu: LCU,
        state: SharedState,
        injection_manager=None,
        skin_scraper=None,
        swiftplay_handler=None,
    ):
        """Initialize phase handler
        
        Args:
            lcu: LCU client instance
            state: Shared application state
            injection_manager: Injection manager instance
            skin_scraper: Skin scraper instance
            swiftplay_handler: Swiftplay handler instance
        """
        self.lcu = lcu
        self.state = state
        self.injection_manager = injection_manager
        self.skin_scraper = skin_scraper
        self.swiftplay_handler = swiftplay_handler
    
    def handle_phase_change(self, phase: str, previous_phase: str):
        from threads.handlers.champ_select_reset import note_phase_for_reset
        note_phase_for_reset(self.state, phase)
        log.info(f"[phase] Phase transition: {previous_phase} → {phase} (swiftplay={self.state.is_swiftplay_mode}, extracted={len(self.state.swiftplay_extracted_mods)}, queue={self.state.current_queue_id})")
        if self.injection_manager:
            if phase in _GAME_RUNS_PHASES:
                # The game's files are restored the moment its process exits,
                # whatever ends it: its end, a crash, Alt+F4
                self.injection_manager.watch_game_exit()
                if phase == "InProgress":
                    # The game runs with the skin loaded: put its own files back
                    # while it runs, before Vanguard's file check sees them
                    self.injection_manager.restore_loaded_game()
            elif phase in _GAME_LEFT_PHASES:
                # Should the watch have missed it: the game was left (its end,
                # or the client offering to reconnect): restored now, or as a
                # game still running exits
                self.injection_manager.restore_game_files()
        if phase == "Matchmaking":
            # A queue starts: a patch left by a game that never happened (a
            # dodge straight back into the queue) goes back now. Nothing is
            # applied before champion select, Swiftplay included
            if self.injection_manager:
                self.injection_manager.restore_game_files()
            if self.state.is_swiftplay_mode:
                log.info("[phase] Matchmaking phase detected in Swiftplay mode - triggering injection")
                if self.swiftplay_handler:
                    self.swiftplay_handler.monitor_swiftplay_matchmaking()
                    if not self.swiftplay_handler._injection_triggered:
                        self.swiftplay_handler.trigger_swiftplay_injection()
        
        elif phase == "ChampSelect":
            # Swiftplay/Quickplay queue ID fallback - handles race condition where game_mode_detector
            # hasn't set is_swiftplay_mode yet when we enter ChampSelect
            if not self.state.is_swiftplay_mode and self.state.current_queue_id in SWIFTPLAY_QUEUE_IDS:
                log.info(f"[phase] ChampSelect - queue ID {self.state.current_queue_id} detected, setting Swiftplay mode")
                self.state.is_swiftplay_mode = True
                # Ensure handler state is initialized
                if self.swiftplay_handler:
                    self.swiftplay_handler._injection_triggered = False
                    self.swiftplay_handler._last_matchmaking_state = None

            log.debug(f"[phase] ChampSelect detected - is_swiftplay_mode={self.state.is_swiftplay_mode}, extracted_mods={len(self.state.swiftplay_extracted_mods)}")
            if self.state.is_swiftplay_mode:
                # Fallback: if Matchmaking phase was missed by the poller, extraction
                # never happened.  Trigger it now before attempting the injection.
                # Guard: skip if extraction already happened (_injection_triggered)
                # or if the injection is already running (WS handler got there first).
                if not self.state.swiftplay_extracted_mods and self.swiftplay_handler:
                    already_handled = (
                        self.swiftplay_handler._injection_triggered
                        or self.swiftplay_handler._apply_lock.locked()
                    )
                    if already_handled:
                        log.debug("[phase] ChampSelect in Swiftplay mode - extraction/injection already handled, skipping")
                    elif self.state.swiftplay_skin_tracking:
                        log.info("[phase] ChampSelect in Swiftplay mode - Matchmaking phase missed, triggering late injection")
                        self.swiftplay_handler.trigger_swiftplay_injection()
                    else:
                        log.warning("[phase] ChampSelect in Swiftplay mode - no tracked skins available for injection")

                if self.state.swiftplay_extracted_mods:
                    log.info("[phase] ChampSelect in Swiftplay mode - running the injection")
                    # Also ensure UI is initialized for Swiftplay mode
                    try:
                        from ui.core.user_interface import get_user_interface
                        user_interface = get_user_interface(self.state, self.skin_scraper)
                        if not user_interface.is_ui_initialized() and not user_interface._pending_ui_initialization:
                            log.info("[phase] ChampSelect in Swiftplay mode - requesting UI initialization")
                            user_interface.request_ui_initialization()
                    except Exception as e:
                        log.warning(f"[phase] Failed to request UI initialization in Swiftplay ChampSelect: {e}")
                    if self.swiftplay_handler:
                        self.swiftplay_handler.run_swiftplay_injection()
                else:
                    if self.swiftplay_handler and self.swiftplay_handler._apply_lock.locked():
                        log.debug("[phase] ChampSelect in Swiftplay mode - injection already running from WS handler")
                    else:
                        log.warning("[phase] ChampSelect in Swiftplay mode - no mods to inject")
            else:
                # Normal ChampSelect handling
                from threads.handlers.champ_select_reset import perform_champ_select_reset
                perform_champ_select_reset(self.state, self.lcu)

                # Backup UI initialization
                try:
                    from ui.core.user_interface import get_user_interface
                    user_interface = get_user_interface(self.state, self.skin_scraper)
                    if not user_interface.is_ui_initialized() and not user_interface._pending_ui_initialization:
                        log.info("[phase] ChampSelect detected - requesting UI initialization (backup)")
                        user_interface.request_ui_initialization()
                except Exception as e:
                    log.warning(f"[phase] Failed to request UI initialization in ChampSelect: {e}")
        
        elif phase == "GameStart":
            if self.state.is_swiftplay_mode and self.state.swiftplay_extracted_mods:
                log.info("[phase] GameStart fallback - not yet injected, triggering now")
                if self.swiftplay_handler:
                    self.swiftplay_handler.run_swiftplay_injection()
            log_action(log, "GameStart detected - UI will be destroyed after injection", "🚀")
        
        elif phase == "InProgress":
            self._handle_in_progress()
        
        elif phase == "EndOfGame":
            self._handle_end_of_game()
        
        elif phase == "ReadyCheck":
            if not self.state.is_swiftplay_mode:
                self._request_ui_destruction()
        
        else:
            # Exit champ select or other phases
            if not self.state.is_swiftplay_mode and phase is not None:
                self._request_ui_destruction()
                self._reset_state()
        
        # Handle lobby exit
        # Don't cleanup Swiftplay if we're transitioning to Matchmaking/ChampSelect (need extracted mods)
        if previous_phase == "Lobby" and phase != "Lobby":
            if self.state.is_swiftplay_mode and self.swiftplay_handler:
                # Only cleanup if we're not going to Matchmaking/ChampSelect (where we need extracted mods)
                if phase not in ["Matchmaking", "ReadyCheck", "ChampSelect", "FINALIZATION", "GameStart", "InProgress"]:
                    self.swiftplay_handler.cleanup_swiftplay_exit()

        # Handle returning to Lobby from a Swiftplay game flow (dodge, decline, etc.)
        # Only cleanup if we're NOT returning to a Swiftplay/Quickplay lobby.
        # If the queue is still one of them, user wants to requeue with same skins — preserve tracking.
        if phase == "Lobby" and previous_phase in _SWIFTPLAY_ACTIVE_PHASES:
            if self.state.is_swiftplay_mode and self.swiftplay_handler:
                # Check if we're still in a Swiftplay/Quickplay lobby
                if self.state.current_queue_id in SWIFTPLAY_QUEUE_IDS:
                    self.swiftplay_handler.discard_swiftplay_preparation()
                    log.info(f"[phase] Returned to Lobby from {previous_phase} - still in Swiftplay queue ({self.state.current_queue_id}), preserving skin tracking")
                else:
                    log.info(f"[phase] Returned to Lobby from {previous_phase} - queue changed, cleaning up Swiftplay state")
                    self.swiftplay_handler.cleanup_swiftplay_exit()
    
    def _handle_in_progress(self):
        """Handle InProgress phase"""
        # If the Swiftplay injection is still running, wait for it to finish before
        # destroying the UI — otherwise the injection may be interrupted.
        if self.state.is_swiftplay_mode and self.swiftplay_handler:
            apply_lock = self.swiftplay_handler._apply_lock
            if apply_lock.locked():
                log.info("[phase] InProgress - waiting for the Swiftplay injection to finish before UI destruction")
            # Acquire and immediately release — just waits for any in-flight injection
            if apply_lock.acquire(timeout=30):
                apply_lock.release()
            else:
                log.warning("[phase] InProgress - timed out waiting for the Swiftplay injection after 30s, proceeding anyway")

        try:
            from ui.core.user_interface import get_user_interface
            user_interface = get_user_interface(self.state, self.skin_scraper)
            user_interface.request_ui_destruction()
            log_action(log, "UI destruction requested for InProgress", "")
        except Exception as e:
            log.warning(f"[phase] Failed to request UI destruction for InProgress: {e}")

        # Destroy chroma panel
        chroma_selector = get_chroma_selector()
        if chroma_selector:
            try:
                chroma_selector.panel.request_destroy()
                log.debug("[phase] Chroma panel destroy requested for InProgress")
            except Exception as e:
                log.debug(f"[phase] Error destroying chroma panel: {e}")
    
    def _handle_end_of_game(self):
        """Handle EndOfGame phase"""
        try:
            from ui.core.user_interface import get_user_interface
            user_interface = get_user_interface(self.state, self.skin_scraper)
            user_interface.request_ui_destruction()
            log_action(log, "UI destruction requested for EndOfGame", "")
        except Exception as e:
            log.warning(f"[phase] Failed to request UI destruction for EndOfGame: {e}")

        if self.injection_manager:
            try:
                self.injection_manager.stop_injection()
                log_action(log, "Stopped the injection for EndOfGame", "🛑")
            except Exception as e:
                log.warning(f"[phase] Failed to stop the injection: {e}")

        # Clean up Swiftplay state after game ends to prevent stale data
        if self.state.is_swiftplay_mode and self.swiftplay_handler:
            log.info("[phase] EndOfGame - cleaning up Swiftplay state")
            self.swiftplay_handler.cleanup_swiftplay_exit()
    
    def _request_ui_destruction(self):
        """Request UI destruction"""
        try:
            from ui.core.user_interface import get_user_interface
            user_interface = get_user_interface(self.state, self.skin_scraper)
            user_interface.request_ui_destruction()
            log_action(log, "UI destruction requested", "")
        except Exception as e:
            log.warning(f"[phase] Failed to request UI destruction: {e}")
    
    def _reset_state(self):
        """Reset state for phase exit"""
        self.state.hovered_champ_id = None
        self.state.locked_champ_id = None
        self.state.locked_champ_timestamp = 0.0
        self.state.players_visible = 0
        self.state.locks_by_cell.clear()
        self.state.all_locked_announced = False
        self.state.loadout_countdown_active = False
        self.state.last_hover_written = False
        # Note: is_swiftplay_mode is NOT cleared here.  It is only cleared
        # via cleanup_swiftplay_exit() which also handles the associated
        # tracking/mods state atomically.  Clearing the flag alone would
        # leave orphaned swiftplay_extracted_mods / swiftplay_skin_tracking.

