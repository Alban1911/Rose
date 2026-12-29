#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Skin Name Resolver
Resolves skin name for injection based on state (historic, random, or hovered)
"""

import logging
import time
from typing import Optional

from injection.core.selection import chroma_map_of, injection_name
from state import SharedState
from state.core.selection import HISTORIC, RANDOM, Selection, read_selection
from utils.core.logging import get_logger

log = get_logger()


class SkinNameResolver:
    """Resolves skin name for injection"""
    
    def __init__(self, state: SharedState, skin_scraper=None):
        """Initialize skin name resolver
        
        Args:
            state: Shared application state
            skin_scraper: Skin scraper instance
        """
        self.state = state
        self.skin_scraper = skin_scraper
        # Prevent log spam when UI state is not ready yet (this resolver can be polled frequently).
        self._no_skin_id_last_log_ts: float = 0.0
        self._no_skin_id_last_payload = None
        self._no_skin_id_suppressed: int = 0

    def _log_no_skin_id_available(self) -> None:
        """Rate-limit 'no skin id' logs to avoid spam in tight polling loops."""
        # Keep payload small but useful for diagnosis.
        payload = (
            getattr(self.state, "last_hovered_skin_id", None),
            getattr(self.state, "last_hovered_skin_key", None),
            getattr(self.state, "phase", None),
        )

        now = time.monotonic()
        interval_s = 2.0

        # If state changed, log immediately (and flush suppressed count).
        if payload != self._no_skin_id_last_payload:
            if self._no_skin_id_suppressed:
                log.debug(f"[INJECT] (suppressed {self._no_skin_id_suppressed} repeated 'no skin id' messages)")
            self._no_skin_id_last_payload = payload
            self._no_skin_id_last_log_ts = now
            self._no_skin_id_suppressed = 0
            log.debug(
                "[INJECT] No skin ID available yet "
                f"(last_hovered_skin_id={payload[0]}, last_hovered_skin_key={payload[1]}, phase={payload[2]})"
            )
            return

        # Same payload: rate limit.
        if (now - self._no_skin_id_last_log_ts) >= interval_s:
            suffix = f" (suppressed {self._no_skin_id_suppressed} repeats)" if self._no_skin_id_suppressed else ""
            self._no_skin_id_last_log_ts = now
            self._no_skin_id_suppressed = 0
            log.debug(
                "[INJECT] No skin ID available yet "
                f"(last_hovered_skin_id={payload[0]}, last_hovered_skin_key={payload[1]}, phase={payload[2]}){suffix}"
            )
        else:
            self._no_skin_id_suppressed += 1
    
    def resolve_injection_name(self, selection: Optional[Selection] = None) -> Optional[str]:
        """Resolve injection name based on current state
        
        Args:
            selection: What to resolve it from (the current one by default)

        Returns:
            Injection name (e.g., "skin_1234" or "chroma_5678") or None
        """
        if selection is None:
            selection = read_selection(self.state)
        name = injection_name(selection, chroma_map_of(self.skin_scraper))
        if name is None:
            self._log_no_skin_id_available()
        elif selection.historic_mod_path:
            log.info(f"[HISTORIC] Using historic custom mod for injection: {selection.historic_mod_path} ({name})")
        elif selection.skin_from == HISTORIC:
            log.info(f"[HISTORIC] Using historic skin for injection: {name}")
        elif selection.skin_from == RANDOM:
            log.info(f"[RANDOM] Injecting random skin: {getattr(self.state, 'random_skin_name', None)} ({name})")
        else:
            log.debug(f"[INJECT] Using the skin shown: {name}")
        return name
    
    def build_skin_label(self) -> Optional[str]:
        """Build clean skin label for logging
        
        Returns:
            Clean skin label or None
        """
        raw = self.state.last_hovered_skin_key or self.state.last_hovered_skin_slug \
            or (str(self.state.last_hovered_skin_id) if self.state.last_hovered_skin_id else None)
        
        if not raw:
            return None
        
        try:
            champ_id = self.state.locked_champ_id or self.state.hovered_champ_id
            cname = ""
            if champ_id and self.skin_scraper and self.skin_scraper.cache.is_loaded_for_champion(champ_id):
                cname = self.skin_scraper.cache.champion_name or ""

            # Get skin name from LCU
            base = ""
            if self.state.last_hovered_skin_id and self.skin_scraper and self.skin_scraper.cache.is_loaded_for_champion(champ_id):
                skin_data = self.skin_scraper.cache.get_skin_by_id(self.state.last_hovered_skin_id)
                if skin_data:
                    base = skin_data.get('skinName', '').strip()
            
            if not base:
                base = (raw or "").strip()

            # Normalize spaces and apostrophes
            base_clean = base.replace(" ", " ").replace("'", "'")
            c_clean = (cname or "").replace(" ", " ").replace("'", "'")

            # Remove champion prefix if present
            if c_clean and base_clean.lower().startswith(c_clean.lower() + " "):
                base_clean = base_clean[len(c_clean) + 1:].lstrip()
            elif c_clean and base_clean.lower().endswith(" " + c_clean.lower()):
                base_clean = base_clean[:-(len(c_clean) + 1)].rstrip()

            # Check if champion name is already included
            nb = base_clean.lower().strip() if base_clean else ""
            nc = c_clean.lower().strip() if c_clean else ""
            if nc and (nc in nb.split()):
                final_label = base_clean
            else:
                final_label = (base_clean + (" " + c_clean if c_clean else "")).strip()
            
            return final_label
        except Exception:
            return raw or ""

