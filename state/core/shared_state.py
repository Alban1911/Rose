#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Shared state for the application
"""

# Standard library imports
import threading
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, List, Optional, TypedDict

if TYPE_CHECKING:
    from injection.mods.mod_source import ModSource


class SelectedCustomMod(TypedDict, total=False):
    """The custom skin mod picked for the injection."""

    skin_id: int
    storage_skin_id: int
    target_skin_ids: List[int]
    champion_id: Optional[int]
    mod_name: str
    display_name: Optional[str]
    relative_path: str
    source: "ModSource"


# The selection the injection applies (state.core.selection reads it): a change
# wakes SharedState.selection_listener, which builds its patch ahead. A field
# read_selection reads and this misses leaves the injection an earlier selection
_SELECTION_FIELDS = frozenset({
    "last_hovered_skin_id", "selected_chroma_id", "locked_champ_id",
    "random_mode_active", "random_skin_id", "historic_mode_active", "historic_skin_id",
    "owned_skin_ids", "current_game_mode",
    "selected_custom_mod", "selected_map_mod",
    "selected_font_mod", "selected_announcer_mod", "selected_other_mods",
    "selected_map_mods",  # one map mod per map
    "current_map_id",  # the lobby's map: the selected mods are prepared for it first
})

# The map a game is on before a lobby says otherwise: Summoner's Rift
DEFAULT_MAP_ID = 11


@dataclass
class SharedState:
    """Shared state between threads"""

    def __setattr__(self, name, value):
        if name in _SELECTION_FIELDS:
            self.update_selection(**{name: value})
        else:
            object.__setattr__(self, name, value)

    def update_selection(self, **changes) -> None:
        """Change several fields of the selection as one: whoever reads it
        (state.core.selection.read_selection) sees all of the changes or none
        of them, and its patch is built ahead once."""
        lock = self.__dict__.get("selection_lock")  # None while the state is being made
        with lock if lock is not None else nullcontext():
            changed = [name for name, value in changes.items() if self._store_selection(name, value)]
        listener = self.__dict__.get("selection_listener")
        if changed and listener is not None:
            try:
                listener(changed[0])
            except Exception:  # noqa: BLE001 - a selection is never refused for this
                pass

    def _store_selection(self, name, value) -> bool:
        """Set one field of the selection. Whether that changes it."""
        changed = self.__dict__.get(name, None) != value
        object.__setattr__(self, name, value)
        # One map mod is selected per map (selected_map_mods); selected_map_mod
        # is the one of the map this game is on, which the injection reads.
        # Setting it directly (None when its file is gone) changes that map's.
        if name == "selected_map_mod":
            picks = dict(self.__dict__.get("selected_map_mods") or {})
            on_map = (value.get("map") if isinstance(value, dict) else None) or \
                self.__dict__.get("current_map_id") or DEFAULT_MAP_ID
            if value is None:
                picks.pop(on_map, None)
            else:
                picks[on_map] = value
            if picks != (self.__dict__.get("selected_map_mods") or {}):
                object.__setattr__(self, "selected_map_mods", picks)
                object.__setattr__(self, "selected_map_mod",
                                   picks.get(self.__dict__.get("current_map_id") or DEFAULT_MAP_ID))
        elif name in ("current_map_id", "selected_map_mods"):
            picks = self.__dict__.get("selected_map_mods") or {}
            object.__setattr__(self, "selected_map_mod",
                               picks.get(self.__dict__.get("current_map_id") or DEFAULT_MAP_ID))
        return changed

    # Held while the selection is changed or read whole. First, for the fields after it
    selection_lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False, compare=False)
    # Called with a field's name when the selection the injection applies changes
    selection_listener: Optional[Callable[[str], None]] = field(default=None, repr=False, compare=False)
    phase: Optional[str] = None
    hovered_champ_id: Optional[int] = None
    locked_champ_id: Optional[int] = None
    locked_champ_timestamp: float = 0.0  # Time when champion was locked
    last_hovered_skin_key: Optional[str] = None
    last_hovered_skin_id: Optional[int] = None
    last_hovered_skin_slug: Optional[str] = None
    selected_skin_id: Optional[int] = None  # Skin ID selected in LCU (owned skin)
    owned_skin_ids: set = field(default_factory=set)  # All owned skin IDs from LCU inventory
    processed_action_ids: set = field(default_factory=set)
    stop: bool = False
    players_visible: int = 0
    locks_by_cell: dict[int, int] = field(default_factory=dict)
    all_locked_announced: bool = False
    local_cell_id: Optional[int] = None
    
    # Loadout timer
    loadout_countdown_active: bool = False
    loadout_t0: float = 0.0
    loadout_left0_ms: int = 0
    last_remain_ms: int = 0  # Remaining time in milliseconds
    last_hover_written: bool = False
    timer_lock: threading.Lock = field(default_factory=threading.Lock)
    ticker_seq: int = 0
    current_ticker: int = 0
    
    
    # Skin write config
    skin_write_ms: int = 2000
    injection_completed: bool = False  # Flag to prevent UI detection restart after injection
    inject_batch: Optional[str] = None
    
    # Chroma selection
    selected_chroma_id: Optional[int] = None  # Selected chroma ID (None = base skin)
    selected_form_path: Optional[str] = None  # Selected Form file path for Elementalist Lux
    pending_chroma_selection: bool = False  # Flag to indicate chroma panel is open
    
    # UI state management
    reset_skin_notification: bool = False  # Flag to reset skin notification debouncing
    chroma_panel_open: bool = False

    # Per-game ChampSelect reset coordination shared by the HTTP poller and
    # WebSocket phase handler.
    champ_select_reset_done: bool = False
    reset_last_locked: bool = False
    champ_select_generation: int = 0
    
    # Language detection
    current_language: Optional[str] = None  # Current client language (e.g., 'en', 'fr', 'de')
    current_locale: Optional[str] = None  # Current client locale (e.g., 'en_US', 'fr_FR')
    
    # Game mode detection
    current_game_mode: Optional[str] = None  # Current game mode (ARAM, CLASSIC, SWIFT_PLAY, etc.)
    current_map_id: Optional[int] = None  # Current map ID (12 = ARAM, 11 = SR)
    current_queue_id: Optional[int] = None  # Current queue ID (2400 = ARAM: Mayhem, etc.)
    chroma_panel_skin_name: Optional[str] = None  # Base skin name when panel was opened (to avoid re-detecting same skin)
    is_swiftplay_mode: bool = False  # Flag to indicate if we're in Swiftplay mode

    # Swiftplay skin tracking - maps champion ID to last detected skin ID
    swiftplay_skin_tracking: dict = field(default_factory=dict)  # {champion_id: skin_id}
    swiftplay_extracted_mods: list = field(default_factory=list)  # List of extracted mod folder names for Swiftplay injection
    swiftplay_lock: threading.Lock = field(default_factory=threading.Lock)  # Protects swiftplay state mutations
    
    # UIA Detection
    ui_last_text: Optional[str] = None  # Last detected skin name from UI
    ui_skin_id: Optional[int] = None  # Last detected skin ID from UI
    ui_last_text_champion_id: Optional[int] = None  # Champion associated with the cached UI text
    ui_last_text_generation: int = -1  # ChampSelect generation associated with the cached UI text
    ui_last_text_timestamp: float = 0.0  # Monotonic timestamp for late-lock replay validation
    
    # Random skin selection
    random_skin_name: Optional[str] = None  # Selected random skin for injection
    random_skin_id: Optional[int] = None  # Selected random skin/chroma ID for injection
    random_mode_active: bool = False  # Tracks if randomization is active

    # Historic mode (remember last injected unowned skin per champion)
    historic_mode_active: bool = False  # Tracks if HistoricMode is active
    historic_skin_id: Optional[int] = None  # Skin/chroma ID to use for HistoricMode
    historic_first_detection_done: bool = False  # Whether first skin detection happened for current champ
    
    # Thread references for cross-thread access
    ui_skin_thread = None  # Reference to UISkinThread instance
    
    # Champion exchange detection
    champion_exchange_triggered = False  # Flag to hide UI during champion exchange
    
    # Own champion lock tracking
    own_champion_locked: bool = False
    
    selected_custom_mod: Optional[SelectedCustomMod] = None
    # The map mod selected for each map ({map id: its selection}); the
    # injection reads selected_map_mod, kept as the one of this game's map
    selected_map_mods: dict = field(default_factory=dict, repr=False)

    # Party mode - P2P skin sharing with friends
    party_mode_enabled: bool = False
    party_token: Optional[str] = None  # Our party token for sharing
    party_manager = None  # Reference to PartyManager instance
