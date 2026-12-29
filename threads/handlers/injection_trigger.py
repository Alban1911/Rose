#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Injection Trigger
Handles triggering skin injection based on countdown timer
"""

import logging
import threading
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Callable, Optional

from config import BASE_SKIN_VERIFICATION_WAIT_S, LOG_SEPARATOR_WIDTH
from lcu import LCU
from state import SharedState
from state.core.selection import Selection, read_selection
from utils.core.issue_reporter import report_issue
from utils.core.logging import get_logger, log_action
from utils.core.junction import is_junction
from utils.core.utilities import is_default_skin
from injection.config.base_skin_tracker import (
    cancel_tracking as _cancel_skin_tracking,
    on_skin_confirmed as _on_skin_confirmed,
    start_tracking as _start_skin_tracking,
)
from injection.classic import is_classic_game_mode
from injection.core.results import (
    FAILED,
    FRIENDS_SKIN,
    MISSING,
    NEEDS_REFRESH,
    NO_CLASSIC,
    NOT_PLACED,
    REASONS,
    WITHOUT_SKIN,
    Part,
    report_left_out,
    settle,
    skin_label,
)
from injection.core.selection import Forgotten, chroma_map_of, is_of_its_champion, skin_plan, with_remembered_mods
from injection.game.game_monitor import make_game_ended_callback
from injection.mods.manifest import find_saved_mod
from injection.mods.mod_source import ModSource

if TYPE_CHECKING:
    from injection.mods.storage import ModStorageService

log = get_logger()


class InjectionTrigger:
    
    def __init__(
        self,
        lcu: LCU,
        state: SharedState,
        injection_manager=None,
        skin_scraper=None,
    ):
        """Initialize injection trigger
        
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
        self._last_refusal: Optional[tuple] = None

    def _warn_refusal_once(self, reason: str, skin_id, champion_id) -> None:
        """Warn about a refused injection once per skin/champion pair.

        The loadout ticker calls trigger_injection on every tick inside the threshold
        window and a refusal does not end the window (the player may still change the
        selection), so without this the same WARNING repeats ~1000 times per second.
        """
        key = (reason, skin_id, champion_id)
        if key == self._last_refusal:
            return
        self._last_refusal = key
        log.warning(
            "[INJECT] Refusing to inject skin %s for champion %s: %s",
            skin_id,
            champion_id,
            reason,
        )

    @staticmethod
    def _lazy_mod_storage() -> Callable[[], "ModStorageService"]:
        """A getter of one ModStorageService, made at its first call: most
        injections read no saved mod."""
        storage = []

        def get():
            if not storage:
                from injection.mods.storage import ModStorageService
                storage.append(ModStorageService())
            return storage[0]
        return get

    @staticmethod
    def _current_source(picked: dict, mod_storage: Callable[[], "ModStorageService"]) -> Optional[ModSource]:
        """Where the injection takes a picked map, font, announcer or other
        mod from now. A pick keeps the source its mod had when it was picked,
        and the mod may have been replaced or deleted since: the mod is looked
        up again by the pick's path (*mod_storage()*). The
        pick's own source when that names no saved mod (a pick without a
        path, a manifest that cannot be read)."""
        source = picked.get("source")
        relative_path = picked.get("relative_path")
        if not relative_path:
            return source
        try:
            saved = mod_storage().saved_mod(str(relative_path))
        except Exception as e:
            log.debug(f"[INJECT] Could not look up {relative_path} again, its pick's source is used: {e}")
            return source
        return saved.source if saved is not None else source

    def _adopt_remembered_mods(self, before: Selection, after: Selection, forgotten: Forgotten) -> None:
        """Select in the shared state the remembered mods *after* has over
        *before* (the menus and friends then show them), and take out of the
        history those that are not there any more."""
        found = {
            f"selected_{name}": getattr(after, name)
            for name in ("custom_mod", "map_mod", "font_mod", "announcer_mod")
            if getattr(after, name) is not getattr(before, name)
        }
        if after.other_mods != before.other_mods:
            found["selected_other_mods"] = list(after.other_mods)
        for name, mod in found.items():
            setattr(self.state, name, mod)
        try:
            from utils.core.mod_historic import clear_historic_mod, write_historic_mod

            for mod_type in forgotten.types:
                clear_historic_mod(mod_type)
                log.info(f"[HISTORIC] Forgot the saved {mod_type} mod: it is not there any more")
            if forgotten.others_kept:
                write_historic_mod("other", forgotten.others_kept)
            elif forgotten.others_kept is not None:
                clear_historic_mod("other")
        except Exception as e:
            log.debug(f"[HISTORIC] Failed to update the saved mods: {e}")

    def trigger_injection(self, name: str, ticker_id: int, cname: str = "", selection: Optional[Selection] = None):
        """Trigger injection for a skin/chroma
        
        Args:
            name: Injection name (e.g., "skin_1234" or "chroma_5678")
            ticker_id: Ticker ID for logging
            cname: Champion name (optional)
            selection: What *name* was resolved from: the whole injection goes
                by it, whatever changes meanwhile (the current one by default)
        """
        if not name:
            log.error("=" * LOG_SEPARATOR_WIDTH)
            log.error(f"INJECTION FAILED - NO SKIN ID AVAILABLE")
            log.error(f"   Loadout Timer: #{ticker_id}")
            log.error("=" * LOG_SEPARATOR_WIDTH)
            return
        
        if selection is None:
            selection = read_selection(self.state)
        if selection.skin_id is None:
            # No skin is shown yet: the one the name says
            _kind, _, named = name.partition("_")
            selection = replace(selection, shown_skin_id=int(named) if named.isdigit() else None)

        if not is_of_its_champion(selection):
            self._warn_refusal_once("champion mismatch", selection.skin_id, selection.champion_id)
            return
        self.state.last_hover_written = True
        selected_custom_mod = selection.custom_mod
        mod_name = None
        if selected_custom_mod:
            mod_name = selected_custom_mod.get("mod_name")
        
        # Collect all selected mods for log message
        mod_labels = []
        if mod_name:
            mod_labels.append(f"{mod_name} (SKIN_{selected_custom_mod.get('skin_id', selection.shown_skin_id)})")
        else:
            mod_labels.append(name.upper())
        for kind, mod in (("MAP", selection.map_mod), ("FONT", selection.font_mod),
                          ("ANNOUNCER", selection.announcer_mod)):
            if mod:
                mod_labels.append(f"{kind}: {mod.get('mod_name', kind.title())}")
        if selection.other_mods:
            other_names = [mod.get("mod_name", "Other") for mod in selection.other_mods]
            mod_labels.append(f"OTHER: {', '.join(other_names)}")
        
        # Build injection log message with all mods
        injection_label = " + ".join(mod_labels)
        
        log.info("=" * LOG_SEPARATOR_WIDTH)
        log.info(f"PREPARING INJECTION >>> {injection_label} <<<")
        log.info(f"   Loadout Timer: #{ticker_id}")
        log.info("=" * LOG_SEPARATOR_WIDTH)

        try:
            # Mods used before join the selection where none is picked, so that
            # the Custom Mods UI need not be opened
            chroma_map = chroma_map_of(self.skin_scraper)
            picked = selection
            selection, forgotten = with_remembered_mods(
                picked, chroma_map, categories=bool(getattr(self.injection_manager, "injector", None)))
            self._adopt_remembered_mods(picked, selection, forgotten)

            # Friends get the skin injected now, not what the client shows once the
            # base skin is forced below. Kept with the saved custom mod
            # auto-selected, so friends get that mod too
            party_manager = getattr(self.state, "party_manager", None)
            if party_manager and getattr(party_manager, "enabled", False):
                try:
                    party_manager.freeze_my_selection(selection)
                except Exception as e:
                    log.debug(f"[PARTY] Could not keep our selection for friends: {e}")

            # What the patch built ahead holds comes from the same plan
            # (InjectionManager._selection_packages)
            plan = skin_plan(selection, chroma_map)
            effective_skin_id, champion_id = selection.skin_id, selection.champion_id

            # If custom skin mod is selected, inject it: its own skin_id says
            # the base skin to inject, whatever skin the client shows
            if selection.custom_mod:
                if plan.force_owned is not None:
                    self._force_owned_skin(plan.force_owned)
                    log.info(
                        "[INJECT] Custom mod targets owned skin %s; "
                        "keeping the real owned skin and injecting the mod only",
                        plan.force_owned,
                    )
                elif plan.archive:
                    log.info(
                        "[INJECT] Custom mod targets unowned skin %s; "
                        "injecting carrier %s + custom mod",
                        selection.custom_mod.get("skin_id"),
                        plan.archive,
                    )
                else:
                    log.info(
                        "[INJECT] Custom mod targets the champion base skin %s; "
                        "injecting custom mod only",
                        selection.custom_mod.get("skin_id"),
                    )
                self._inject_custom_mod(
                    selection.custom_mod, base_skin_name=plan.archive, champion_name=cname, selection=selection)
                return
            
            # If only map/font/announcer/other mods are selected (no custom skin mod), inject them
            if selection.has_shared_mods:
                if plan.archive:
                    log.info(f"[INJECT] Mod(s) selected + unowned skin {effective_skin_id}, "
                             f"injecting {plan.archive} with them")
                elif plan.force_owned is not None:
                    self._force_owned_skin(plan.force_owned)
                    log.info(f"[INJECT] Mod(s) selected + owned skin {plan.force_owned}: "
                             "forced in the client, injecting the mod(s)")
                else:
                    log.info(f"[INJECT] Mod(s) selected, injecting them (skin: {name})")
                self._inject_other_mods(
                    effective_skin_id, champion_id, base_skin_name=plan.archive, champion_name=cname,
                    selection=selection)
                return
            
            # Skip injection for base/default skins (only if no mods are selected and
            # historic mode is not active — if historic is active, the skin resolver
            # already overrides to the saved skin and injection should proceed normally)
            historic_active, random_active = selection.historic, selection.random
            is_default = effective_skin_id is not None and is_default_skin(effective_skin_id)
            if is_default and not historic_active and not random_active:
                if self.injection_manager and self._has_party_skins():
                    # Our champion keeps its default skin, but friends' skins still need an injection
                    log.info(f"[INJECT] default skin (skinId={effective_skin_id}) - injecting party members' skins only")
                    self._inject_party_skins_only()
                else:
                    log.info(f"[INJECT] skipping injection for default skin (skinId={effective_skin_id}) - no mods selected")
                if champion_id:
                    from utils.core.historic import clear_historic_entry
                    clear_historic_entry(int(champion_id))
                    log.info(f"[HISTORIC] Cleared historic entry for champion {champion_id} (default skin played)")

            # Force owned skins/chromas via LCU (a chroma owned without its skin
            # can't be picked, so it is injected)
            elif plan.force_owned is not None:
                self._force_owned_skin(plan.force_owned)
                # Still run injection so our skin + friends' party skins are applied
                if self.injection_manager:
                    self.injection_manager.inject_skin_immediately(
                        name,
                        stop_callback=make_game_ended_callback(self.state),
                        champion_name=cname,
                        champion_id=champion_id,
                        owned=True,
                    )

            # Inject if user doesn't own the hovered skin
            elif self.injection_manager:
                self._inject_unowned_skin(name, cname)
        
        except Exception as e:
            log.warning(f"[loadout #{ticker_id}] injection setup failed: {e}")

    def _force_owned_skin(self, skin_id: int):
        """Force owned skin/chroma selection via LCU"""
        log.info(f"[INJECT] User owns this skin/chroma (skinId={skin_id}), forcing selection via LCU")
        
        champ_id = self.state.locked_champ_id or self.state.hovered_champ_id
        if champ_id and self.lcu:
            target_skin_id = skin_id
            log.info(f"[INJECT] Forcing owned skin/chroma (skinId={target_skin_id})")
            
            forced_successfully = False
            
            # Find the user's action ID to update
            try:
                sess = self.lcu.session or {}
                actions = sess.get("actions") or []
                my_cell = self.state.local_cell_id
                
                action_found = False
                is_action_completed = False
                
                for rnd in actions:
                    for act in rnd:
                        if act.get("actorCellId") == my_cell and act.get("type") == "pick":
                            action_id = act.get("id")
                            is_action_completed = act.get("completed", False)
                            action_found = True
                            
                            if not is_action_completed:
                                if action_id is not None:
                                    if self.lcu.set_selected_skin(action_id, target_skin_id):
                                        log.info(f"[INJECT] Owned skin/chroma forced via action")
                                        forced_successfully = True
                                    else:
                                        log.debug(f"[INJECT] Action-based approach failed")
                            break
                    if action_found:
                        break
                
                # Try my-selection endpoint if action-based failed
                if not forced_successfully:
                    if self.lcu.set_my_selection_skin(target_skin_id):
                        log.info(f"[INJECT] Owned skin/chroma forced via my-selection")
                        forced_successfully = True
                    else:
                        log.warning(f"[INJECT] Failed to force owned skin/chroma")
                
                # Verify the change
                if forced_successfully:
                    if not getattr(self.state, 'random_mode_active', False):
                        time.sleep(BASE_SKIN_VERIFICATION_WAIT_S)
                        verify_sess = self.lcu.session or {}
                        verify_team = verify_sess.get("myTeam") or []
                        for player in verify_team:
                            if player.get("cellId") == my_cell:
                                current_skin = player.get("selectedSkinId")
                                if current_skin == target_skin_id:
                                    log.info(f"[INJECT] Owned skin/chroma verified: {current_skin}")
                                else:
                                    log.warning(f"[INJECT] Verification failed: {current_skin} != {target_skin_id}")
                                break
                    else:
                        log.info(f"[INJECT] Skipping verification wait in random mode")
            
            except Exception as e:
                log.warning(f"[INJECT] Error forcing owned skin/chroma: {e}")
    
    def _inject_unowned_skin(self, name: str, cname: str):
        try:
            # Force base skin selection via LCU before injecting
            champ_id = self.state.locked_champ_id or self.state.hovered_champ_id
            if champ_id:
                base_skin_id = champ_id * 1000
                
                # Read actual current selection from LCU session
                actual_lcu_skin_id = None
                try:
                    sess = self.lcu.session or {}
                    my_team = sess.get("myTeam") or []
                    my_cell = self.state.local_cell_id
                    for player in my_team:
                        if player.get("cellId") == my_cell:
                            actual_lcu_skin_id = player.get("selectedSkinId")
                            if actual_lcu_skin_id is not None:
                                actual_lcu_skin_id = int(actual_lcu_skin_id)
                            break
                except Exception as e:
                    log.debug(f"[INJECT] Failed to read actual LCU skin ID: {e}")
                
                # Only force base skin if current selection is not already base skin
                if actual_lcu_skin_id is None or actual_lcu_skin_id != base_skin_id:
                    self._force_base_skin(base_skin_id)
            
            # Create callback to check if game ended
            game_ended_callback = make_game_ended_callback(self.state)
            
            # Inject skin in a separate thread
            log.info(f"[INJECT] Starting injection: {name}")
            
            injected_champion_id = self.state.locked_champ_id

            def run_injection():
                try:
                    if not self.lcu.ok:
                        log.warning(f"[INJECT] LCU not available, skipping injection")
                        return
                    
                    success = self.injection_manager.inject_skin_immediately(
                        name,
                        stop_callback=game_ended_callback,
                        champion_name=cname,
                        champion_id=injected_champion_id
                    )
                    
                    # Clear random state after injection
                    if getattr(self.state, 'random_mode_active', False):
                        self.state.random_skin_name = None
                        self.state.random_skin_id = None
                        self.state.random_mode_active = False
                        log.info("[RANDOM] Random mode cleared after injection")
                    
                    if success:
                        # Persist historic entry
                        try:
                            injected_id = None
                            if isinstance(name, str) and '_' in name:
                                parts = name.split('_', 1)
                                if len(parts) == 2 and parts[1].isdigit():
                                    injected_id = int(parts[1])
                            champ_id = injected_champion_id
                            if champ_id is not None and injected_id is not None:
                                from utils.core.historic import write_historic_entry
                                write_historic_entry(int(champ_id), int(injected_id))
                                log.info(f"[HISTORIC] Stored last injected ID {injected_id} for champion {champ_id}")
                        except Exception as e:
                            log.debug(f"[HISTORIC] Failed to store historic entry: {e}")
                        
                        # Clean up missing mods from historic after injection completes
                        try:
                            from utils.core.mod_historic import get_historic_mod, clear_historic_mod
                            from injection.mods.storage import ModStorageService
                            
                            mod_storage = ModStorageService()
                            mods_root = mod_storage.mods_root
                            
                            def mod_file_exists(relative_path: str) -> bool:
                                """Whether the saved mod is still there: in the manifest, or
                                a file nobody registered."""
                                try:
                                    full_path = mods_root / relative_path.replace("/", "\\")
                                    return find_saved_mod(mods_root, relative_path) is not None or full_path.exists()
                                except Exception as e:
                                    # False clears the user's selection, so say why
                                    log.warning(f"[INJECT] Could not check mod file {relative_path}: {e}")
                                    return False
                            
                            # Check and clean map mod
                            historic_map_path = get_historic_mod("map")
                            if historic_map_path and not mod_file_exists(historic_map_path):
                                clear_historic_mod("map")
                                log.info(f"[MOD_HISTORIC] Cleaned missing map mod from historic: {historic_map_path}")
                            
                            # Check and clean font mod
                            historic_font_path = get_historic_mod("font")
                            if historic_font_path and not mod_file_exists(historic_font_path):
                                clear_historic_mod("font")
                                log.info(f"[MOD_HISTORIC] Cleaned missing font mod from historic: {historic_font_path}")
                            
                            # Check and clean announcer mod
                            historic_announcer_path = get_historic_mod("announcer")
                            if historic_announcer_path and not mod_file_exists(historic_announcer_path):
                                clear_historic_mod("announcer")
                                log.info(f"[MOD_HISTORIC] Cleaned missing announcer mod from historic: {historic_announcer_path}")
                            
                            # Check and clean other mods
                            historic_other_paths = get_historic_mod("other")
                            if historic_other_paths:
                                if isinstance(historic_other_paths, str):
                                    historic_other_paths = [historic_other_paths]
                                elif not isinstance(historic_other_paths, list):
                                    historic_other_paths = []
                                
                                cleaned_paths = [path for path in historic_other_paths if mod_file_exists(path)]
                                
                                if len(cleaned_paths) != len(historic_other_paths):
                                    from utils.core.mod_historic import write_historic_mod
                                    if cleaned_paths:
                                        write_historic_mod("other", cleaned_paths)
                                        removed_count = len(historic_other_paths) - len(cleaned_paths)
                                        log.info(f"[MOD_HISTORIC] Cleaned {removed_count} missing other mod(s) from historic")
                                    else:
                                        clear_historic_mod("other")
                                        log.info(f"[MOD_HISTORIC] Cleared historic other mods (all were missing)")
                        except Exception as e:
                            log.debug(f"[MOD_HISTORIC] Failed to clean up missing mods from historic: {e}")
                        
                        log.info("=" * LOG_SEPARATOR_WIDTH)
                        log.info(f"INJECTION COMPLETED >>> {name.upper()} <<<")
                        log.info(f"   Verify in-game - timing determines if skin appears")
                        log.info("=" * LOG_SEPARATOR_WIDTH)
                    else:
                        log.error("=" * LOG_SEPARATOR_WIDTH)
                        log.error(f"INJECTION FAILED >>> {name.upper()} <<<")
                        log.error("=" * LOG_SEPARATOR_WIDTH)
                        log.error(f"[INJECT] Skin will likely NOT appear in-game")
                    
                    # Request UI destruction after injection
                    try:
                        from ui.core.user_interface import get_user_interface
                        user_interface = get_user_interface(self.state, self.skin_scraper)
                        user_interface.request_ui_destruction()
                        log_action(log, "UI destruction requested after injection completion", "")
                    except Exception as e:
                        log.warning(f"[INJECT] Failed to request UI destruction after injection: {e}")
                except Exception as e:
                    log.error(f"[INJECT] injection thread error: {e}")
            
            injection_thread = threading.Thread(target=run_injection, daemon=True, name="InjectionThread")
            injection_thread.start()

        except Exception as e:
            log.error(f"[INJECT] injection error: {e}")

    def _has_party_skins(self) -> bool:
        """Check if party mode has friends' skins to inject for this game"""
        party_manager = getattr(self.state, "party_manager", None)
        if not party_manager or not getattr(party_manager, "enabled", False):
            return False
        try:
            from party.integration.injection_hook import PartyInjectionHook
            return PartyInjectionHook(party_manager, self.state, self.injection_manager).has_party_skins()
        except Exception as e:
            log.debug(f"[INJECT] Party injection hook not used: {e}")
            return False

    def _inject_party_skins_only(self):
        """Inject only party members' skins (our own champion keeps its default skin)"""
        game_ended_callback = make_game_ended_callback(self.state)

        def run_injection():
            try:
                if not self.lcu.ok:
                    log.warning(f"[INJECT] LCU not available, skipping injection")
                    return
                if self.injection_manager.inject_party_skins_only(stop_callback=game_ended_callback):
                    log.info("[INJECT] Party members' skins injected")
                else:
                    log.warning("[INJECT] Party members' skins were not injected")
            except Exception as e:
                log.error(f"[INJECT] party injection thread error: {e}")

        injection_thread = threading.Thread(target=run_injection, daemon=True, name="PartyInjectionThread")
        injection_thread.start()

    def _force_base_skin(self, base_skin_id: int):
        """Force base skin selection via LCU"""
        log.info(f"[INJECT] Forcing base skin (skinId={base_skin_id})")

        # Temporarily skip base skin handling in client
        self.state.ui_skin_thread._broadcast_skip_base_skin()

        # Hide chroma border/wheel immediately
        try:
            from ui.core.user_interface import get_user_interface
            user_interface = get_user_interface(self.state, self.skin_scraper)
            if user_interface.is_ui_initialized():
                user_interface._schedule_hide_all_on_main_thread()
                log.info("[INJECT] UI hiding scheduled - base skin forced for injection")
        except Exception as e:
            log.warning(f"[INJECT] Failed to schedule UI hide: {e}")
            import traceback
            log.warning(f"[INJECT] UI hide traceback: {traceback.format_exc()}")
        
        base_skin_set_successfully = False
        # Measure just the "force base skin" operation time (LCU PATCH + champ-select action selection),
        # not the later verification sleep.
        t_force0 = time.perf_counter()
        
        try:
            sess = self.lcu.session or {}
            actions = sess.get("actions") or []
            my_cell = self.state.local_cell_id

            # Time the confirmation from before the request: the client's
            # session update can arrive before its answer, and tracked from
            # after it, the next update to confirm the skin was the one that
            # ends champion select
            _start_skin_tracking(base_skin_id)

            action_found = False
            is_action_completed = False
            
            for rnd in actions:
                for act in rnd:
                    if act.get("actorCellId") == my_cell and act.get("type") == "pick":
                        action_id = act.get("id")
                        is_action_completed = act.get("completed", False)
                        action_found = True
                        
                        if not is_action_completed:
                            if action_id is not None:
                                if self.lcu.set_selected_skin(action_id, base_skin_id):
                                    log.info(f"[INJECT] Base skin forced via action")
                                    base_skin_set_successfully = True
                                else:
                                    log.debug(f"[INJECT] Action-based approach failed")
                        break
                if action_found:
                    break
            
            # Try my-selection endpoint if action-based failed
            if not base_skin_set_successfully:
                if self.lcu.set_my_selection_skin(base_skin_id):
                    log.info(f"[INJECT] Base skin forced via my-selection")
                    base_skin_set_successfully = True
                else:
                    log.warning(f"[INJECT] Failed to force base skin")

            # Log the request's timing. The real benchmark is how long until
            # the client confirms the skin change, which the tracker times.
            dt_force_s = None
            threshold_s = None
            if base_skin_set_successfully:
                try:
                    if self.injection_manager is not None:
                        threshold_s = float(getattr(self.injection_manager, "injection_threshold", 0.0))
                    else:
                        from config import get_config_float
                        threshold_s = float(get_config_float("General", "injection_threshold", 0.5))

                    dt_force_s = float(time.perf_counter() - t_force0)
                    log.info(f"[INJECT] Base skin force time: {dt_force_s:.3f}s (threshold: {threshold_s:.3f}s)")
                except Exception as e:
                    log.warning("[INJECT] Could not log the base skin force time: %s", e, exc_info=True)
            
            # Verify the change
            if base_skin_set_successfully:
                if not getattr(self.state, 'random_mode_active', False):
                    time.sleep(BASE_SKIN_VERIFICATION_WAIT_S)
                    verify_sess = self.lcu.session or {}
                    verify_team = verify_sess.get("myTeam") or []
                    for player in verify_team:
                        if player.get("cellId") == my_cell:
                            current_skin = player.get("selectedSkinId")
                            if current_skin != base_skin_id:
                                log.warning(f"[INJECT] Base skin verification failed: {current_skin} != {base_skin_id}")
                                try:
                                    from injection.config.base_skin_tracker import get_stats as _get_skin_stats
                                    stats = _get_skin_stats()
                                    rec_ms = stats.get("recommended_threshold_ms")
                                    hint = "Retry your skin selection. If the warning persists, increase Injection Threshold."
                                    # A recommendation at or under the threshold in use is no reason to raise it
                                    if rec_ms is not None and not (
                                        isinstance(threshold_s, (int, float)) and rec_ms <= threshold_s * 1000
                                    ):
                                        hint = (
                                            f"Based on your history, base skin confirmation takes up to "
                                            f"{stats.get('p90_ms', '?')}ms (p90). "
                                            f"Recommended threshold: {rec_ms}ms ({rec_ms / 1000:.2f}s). "
                                            f"Increase Injection Threshold in Settings."
                                        )
                                    elif isinstance(dt_force_s, (int, float)) and isinstance(threshold_s, (int, float)):
                                        hint = (
                                            f"Base skin force time: {float(dt_force_s):.3f}s, "
                                            f"injection threshold: {float(threshold_s):.3f}s. "
                                            f"Increase Injection Threshold until the warning is gone, then retry."
                                        )
                                    report_issue(
                                        "BASE_SKIN_VERIFY_FAILED",
                                        "warning",
                                        "Base skin verification failed (selected skin may not apply).",
                                        hint=hint,
                                        details={
                                            "expected_skin_id": str(base_skin_id),
                                            "actual_skin_id": str(current_skin),
                                        },
                                        dedupe_window_s=60.0,
                                    )
                                except Exception as e:
                                    log.debug("[INJECT] Could not report base skin verification issue: %s", e)
                            else:
                                log.info(f"[INJECT] Base skin verified: {current_skin}")
                                # Confirms it when no session update did
                                _on_skin_confirmed(current_skin)
                            break
                else:
                    log.info(f"[INJECT] Skipping base skin verification wait in random mode")
            else:
                _cancel_skin_tracking()
                log.warning(f"[INJECT] Failed to force base skin - injection may fail")
        
        except Exception as e:
            # Tracking started before the request: a pending one would be
            # recorded as a timeout when champion select ends
            _cancel_skin_tracking()
            log.error(f"[INJECT] Error forcing base skin: {e}")
            import traceback
            log.error(f"[INJECT] Traceback: {traceback.format_exc()}")
    
    def _inject_custom_mod(self, custom_mod: dict, base_skin_name: Optional[str] = None, champion_name: str = "",
                           selection: Optional[Selection] = None):
        """Inject the custom skin mod *custom_mod* with the other mods picked."""
        self._run_mod_injection(
            custom_mod, custom_mod.get("skin_id"), custom_mod.get("champion_id"), base_skin_name, champion_name,
            selection)

    def _inject_other_mods(self, skin_id, champion_id, base_skin_name: Optional[str] = None, champion_name: str = "",
                           selection: Optional[Selection] = None):
        """Inject the map, font, announcer and other mods picked without a custom skin mod."""
        self._run_mod_injection(None, skin_id, champion_id, base_skin_name, champion_name, selection)

    def _run_mod_injection(self, custom_mod: Optional[dict], skin_id, champion_id,
                           base_skin_name: Optional[str] = None, champion_name: str = "",
                           selection: Optional[Selection] = None):
        """Inject the mods picked from mods storage, each on its own: one that
        cannot go leaves the others in. Only a custom skin mod and the skin it
        is made for go together.
        
        Args:
            custom_mod: Custom mod dictionary, None when only other mods are picked
            skin_id: The skin the mods are injected for
            champion_id: Its champion, else the locked or hovered one
            base_skin_name: Optional carrier skin archive to extract and inject
            champion_name: Optional champion name for base skin extraction
            selection: What the threshold took (the current one by default)
        """
        try:
            if not self.injection_manager:
                log.error("[INJECT] Cannot inject custom mod - injection manager not available")
                return
            
            injector = self.injection_manager.injector
            if not injector:
                log.error("[INJECT] Cannot inject custom mod - injector not available")
                return
            
            if selection is None:
                selection = read_selection(self.state)
            champion_id = champion_id or selection.champion_id
            
            # Clean mods directory first (before extracting base skin and custom mod)
            injector._clean_mods_dir()

            mod_storage = self._lazy_mod_storage()
            # In the order they are given to the build, which places the first
            # first (InjectionManager._selection_packages has the same)
            custom = Part(custom_mod.get("mod_name") or "Custom Mod") if custom_mod else None
            carrier = Part(skin_label(base_skin_name, champion_name)) if base_skin_name else None
            shared: list = []  # (part, its mod, its kind)
            
            if carrier:
                self._link_carrier(injector, carrier, base_skin_name, champion_name, selection)
            if custom and carrier and carrier.reason:
                custom.reason = WITHOUT_SKIN  # alone, it would go on another skin
                log.error("[INJECT] Custom mod left out with the skin it needs: %s", custom.label)
            elif custom:
                self._link_mod(injector, custom, custom_mod.get("source"), "Custom skin")
            else:
                log.info("[INJECT] No custom skin mod selected, injecting base skin + map/font/announcer/other mods only")

            for kind, mod in (("map", selection.map_mod), ("font", selection.font_mod),
                              ("announcer", selection.announcer_mod), *(("other", mod) for mod in selection.other_mods)):
                if mod:
                    part = Part(mod.get("mod_name") or kind.title())
                    shared.append((part, mod, kind))
                    self._link_mod(injector, part, self._current_source(mod, mod_storage), kind.title())
            self._drop_missing_mods(selection, shared)

            parts = [part for part in (custom, carrier) if part] + [part for part, _mod, _kind in shared]
            parts += self._party_parts(injector)
            going = [part for part in parts if part.name is not None]
            if not going:
                log.warning("[INJECT] No mods available to inject (skin, map, font, announcer, or other)")
                report_left_out(parts)
                return

            log.info(f"[INJECT] Injecting mods: {', '.join(part.label for part in going)}"
                     + (f" for skin {skin_id}" if skin_id else ""))

            # The default skin was forced before the carrier was extracted (an
            # owned skin needs no force: the player selects it normally)

            # All mods are already prepared, apply them through the backend
            result = injector._apply(
                [part.name for part in going],
                timeout=120,
                stop_callback=make_game_ended_callback(self.state),
            )
            settle(parts, result)
            if custom and custom.applied and carrier and carrier.reason == NOT_PLACED:
                # The mod took the skin's place in the game's files: it brings
                # the skin whole, and goes first for that
                carrier.needed = False
                log.info(f"[INJECT] {carrier.label} is not needed beside {custom.label}, which replaces it")
            self._remember_applied(selection, champion_id, custom, custom_mod, carrier, base_skin_name, shared)

            applied = [part for part in parts if part.applied]
            left_out = report_left_out(parts)
            outcome = "FAILED" if not applied else "PARTLY APPLIED" if left_out else "COMPLETED"
            say = log.info if applied and not left_out else log.warning if applied else log.error
            say("=" * LOG_SEPARATOR_WIDTH)
            say(f"CUSTOM MOD INJECTION {outcome} >>> {' + '.join(part.label.upper() for part in applied or parts)} <<<")
            if left_out:
                say("   Not in this game: " + ", ".join(
                    f"{part.label} ({REASONS.get(part.reason, part.reason)})" for part in left_out))
            say("=" * LOG_SEPARATOR_WIDTH)
            # Mod selections stay in the state so they persist across games.
            # Users can deselect manually; historic files handle cross-session persistence.
        
        except Exception as e:
            log.error(f"[INJECT] Error injecting custom mod: {e}")
            import traceback
            log.error(f"[INJECT] Traceback: {traceback.format_exc()}")

    def _link_carrier(self, injector, carrier: Part, archive: str, champion_name: str, selection: Selection) -> None:
        """Put the library's skin *archive* in the injection's mods folder and
        force the default skin it replaces. Notes on *carrier* why not."""
        log.info(f"[INJECT] Extracting skin carrier archive: {archive}")
        try:
            classic = is_classic_game_mode(selection.game_mode)
            zp = injector._resolve_zip(
                archive,
                skin_name=archive,
                champion_name=champion_name,
                champion_id=selection.champion_id,
                classic=classic,
            )
            if not zp or not zp.exists():
                carrier.reason = NO_CLASSIC if classic else MISSING
                log.error("[INJECT] Skin left out: %s is not in the skin library", archive)
                return

            # The carrier replaces the champion's default skin: force
            # it now, while the champ select still accepts a change.
            # Extracting the mods takes seconds (a font or announcer
            # pack), and forced after them the client could keep the
            # owned skin last hovered, which the carrier does not replace
            if selection.champion_id:
                try:
                    self._force_base_skin(selection.champion_id * 1000)
                except Exception as e:  # noqa: BLE001 - the client may show it all the same
                    log.error(f"[INJECT] Error forcing the default skin: {e}", exc_info=True)

            linked = injector._link_archive(zp)
            if not linked or not (linked.exists() or is_junction(linked)):
                raise OSError("it could not be linked")
            carrier.name = linked.name
            log.info("[INJECT] Skin carrier archive linked: %s", carrier.name)
        except Exception as e:
            carrier.reason = FAILED
            log.error("[INJECT] Skin left out: %s: %s", archive, e)
            import traceback
            log.debug(f"[INJECT] Traceback: {traceback.format_exc()}")

    @staticmethod
    def _link_mod(injector, part: Part, source: Optional[ModSource], kind: str) -> None:
        """Put a selected mod in the injection's mods folder. Notes on *part*
        why not."""
        try:
            path = getattr(source, "path", None)
            # A mod prepared for another game version is not applied: its
            # placement would be made now, in seconds the game does not wait
            try:
                outdated = path is not None and injector.backend.needs_refresh(path) is True
            except Exception:  # noqa: BLE001 - applied on a doubt
                outdated = False
            if outdated:
                part.reason = NEEDS_REFRESH
                log.warning(f"[INJECT] {kind} mod {part.label} needs a refresh for this game version: not applied")
                return
            part.name = source.put(injector.mods_dir) if source is not None else None
            if part.name is None:
                part.reason = MISSING
                log.error(f"[INJECT] {kind} mod not available (deleted), left out: {part.label}")
            else:
                log.info(f"[INJECT] {kind} mod ready: {part.name}")
        except Exception as e:
            part.reason = FAILED
            log.error(f"[INJECT] Error preparing the {kind.lower()} mod {part.label}: {e}")
            import traceback
            log.debug(f"[INJECT] Traceback: {traceback.format_exc()}")

    def _party_parts(self, injector) -> list:
        """The party members' skins, put in the injection's mods folder."""
        party_manager = getattr(self.state, "party_manager", None)
        if not party_manager or not getattr(party_manager, "enabled", False):
            return []
        try:
            from party.integration.injection_hook import PartyInjectionHook

            party_hook = PartyInjectionHook(party_manager, self.state, self.injection_manager)
            names = (party_hook.prepare_party_mods(injector) if party_hook.is_enabled() else None) or []
            if names:
                log.info(f"[INJECT] Including {len(names)} party/extra mod(s): {'/'.join(names)}")
            return [Part(FRIENDS_SKIN, name) for name in names]
        except Exception as e:
            log.debug(f"[INJECT] Party injection hook not used: {e}")
            return []

    def _drop_missing_mods(self, selection: Selection, shared: list) -> None:
        """Deselect the map, font, announcer and other mods whose file is gone,
        and take them out of the history. The ones left out for another reason
        stay selected: they are still there for the next game."""
        gone = [(mod, kind) for part, mod, kind in shared if part.reason == MISSING]
        if not gone:
            return
        for kind in ("map", "font", "announcer"):
            if any(k == kind for _mod, k in gone) and getattr(self.state, f"selected_{kind}_mod", None) \
                    is getattr(selection, f"{kind}_mod"):
                setattr(self.state, f"selected_{kind}_mod", None)
        others = [mod for mod, kind in gone if kind == "other"]
        if others:
            self.state.selected_other_mods = [
                mod for mod in selection.other_mods if not any(mod is missing for missing in others)]
            if hasattr(self.state, "selected_other_mod") and not self.state.selected_other_mods:
                self.state.selected_other_mod = None
        try:
            from utils.core.mod_historic import clear_historic_mod, get_historic_mod, write_historic_mod

            def key(path) -> str:
                return str(path).replace("\\", "/").lower()

            for mod, kind in gone:
                path = mod.get("relative_path")
                saved = get_historic_mod(kind) if path else None
                if isinstance(saved, str) and key(saved) == key(path):
                    clear_historic_mod(kind)
                    log.info(f"[MOD_HISTORIC] Cleaned missing {kind} mod from historic: {path}")
                elif isinstance(saved, list):
                    kept = [other for other in saved if key(other) != key(path)]
                    if len(kept) != len(saved):
                        write_historic_mod(kind, kept) if kept else clear_historic_mod(kind)
                        log.info(f"[MOD_HISTORIC] Cleaned missing {kind} mod from historic: {path}")
        except Exception as e:
            log.debug(f"[MOD_HISTORIC] Failed to clean up missing mods from historic: {e}")

    def _remember_applied(self, selection: Selection, champion_id, custom: Optional[Part], custom_mod: Optional[dict],
                          carrier: Optional[Part], archive: Optional[str], shared: list) -> None:
        """Remember what this game got, for the next ones: never a skin or a mod
        that was selected and did not make it. The mods are the player's
        choice as well, saved when they are picked: one left out of this game
        only is not taken out of it."""
        try:
            from utils.core.historic import write_historic_entry, write_historic_target
            from utils.core.mod_historic import write_historic_map_mod, write_historic_mod

            path = custom_mod.get("relative_path") if custom_mod else None
            if custom and custom.applied:
                if path and champion_id:
                    write_historic_entry(int(champion_id), f"path:{path}")
                    if custom_mod.get("skin_id"):
                        write_historic_target(int(champion_id), int(custom_mod["skin_id"]))
                    log.debug(f"[HISTORIC] Stored custom mod path for champion {champion_id}: {path}")
            elif custom and custom.reason != MISSING:
                # Selected and still there: what the history holds of the
                # champion is what an earlier game got, and stays
                log.info(f"[HISTORIC] {custom.label} was not in this game: not remembered")
            elif carrier and carrier.applied:
                skin_id = archive.partition("_")[2]
                if selection.champion_id is not None and skin_id.isdigit():
                    write_historic_entry(int(selection.champion_id), int(skin_id))
                    log.info(f"[HISTORIC] Stored last injected ID {skin_id} for champion {selection.champion_id}")

            others, one_left_out = [], False
            for part, mod, kind in shared:
                path = mod.get("relative_path")
                if not path or not part.applied:
                    one_left_out |= kind == "other" and part.reason != MISSING
                    continue
                if kind == "map":
                    on_map = mod.get("map") or getattr(self.state, "current_map_id", None) or 11
                    write_historic_map_mod(on_map, path)
                    log.debug(f"[MOD_HISTORIC] Stored map mod (map {on_map}): {path}")
                elif kind == "other":
                    others.append(path)
                else:
                    write_historic_mod(kind, path)
                    log.debug(f"[MOD_HISTORIC] Stored {kind} mod: {path}")
            if others and not one_left_out:  # this replaces the whole list
                write_historic_mod("other", others)
                log.debug(f"[MOD_HISTORIC] Stored {len(others)} other mod(s): {', '.join(others)}")
        except Exception as e:
            log.debug(f"[MOD_HISTORIC] Failed to store mod selections: {e}")
