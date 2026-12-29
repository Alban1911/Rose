#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
The selection the next game gets, read once and whole.

Several fields of the shared state say together which skin goes in: the skin
shown in the client, the chroma picked on it, the random skin while random mode
is on, the remembered one while Historic mode is. Every stage that needs to know
(the patch built ahead, the injection at the threshold, what friends are told)
reads them here. A stage with an order of its own ends up with another skin: the
one built ahead was the skin shown, whatever the dice had picked.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from typing import FrozenSet, Optional, Tuple, Union

from utils.core.historic import get_custom_mod_path, is_custom_mod_path

HISTORIC, RANDOM, CHROMA, SHOWN = "historic", "random", "chroma", "shown"

# A chroma's ID follows its skin's, within this many
_CHROMA_SPAN = 100


def _to_int(value) -> Optional[int]:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class Selection:
    """What was selected at one moment (read_selection). Never changes: a stage
    keeps the one it started with, whatever the player does meanwhile."""

    champion_id: Optional[int] = None
    shown_skin_id: Optional[int] = None  # in the client: a skin, a chroma or a form
    chroma_id: Optional[int] = None  # picked on it
    historic: bool = False  # Historic mode is on
    historic_value: Union[int, str, None] = None  # its skin ID, or "path:<custom mod>"
    random: bool = False  # random mode is on
    random_skin_id: Optional[int] = None
    owned_skin_ids: FrozenSet[int] = frozenset()
    game_mode: Optional[str] = None
    custom_mod: Optional[dict] = None
    map_mod: Optional[dict] = None
    font_mod: Optional[dict] = None
    announcer_mod: Optional[dict] = None
    other_mods: Tuple[dict, ...] = ()

    @property
    def historic_mod_path(self) -> Optional[str]:
        """The custom mod Historic mode remembers, when it is one."""
        if self.historic and is_custom_mod_path(self.historic_value):
            return get_custom_mod_path(self.historic_value)
        return None

    def _skin(self) -> Tuple[Optional[int], str]:
        if self.historic and self.historic_mod_path is None:
            historic_id = _to_int(self.historic_value)
            if historic_id is not None:
                return historic_id, HISTORIC
        if self.random and self.random_skin_id is not None:
            return self.random_skin_id, RANDOM
        shown, chroma = self.shown_skin_id, self.chroma_id
        if shown and chroma and shown < chroma < shown + _CHROMA_SPAN:
            return chroma, CHROMA
        return shown, SHOWN

    @property
    def skin_id(self) -> Optional[int]:
        """The skin, chroma or form this game gets: Historic mode's, else the
        random one, else the chroma picked on the skin shown, else that skin."""
        return self._skin()[0]

    @property
    def skin_from(self) -> str:
        """What *skin_id* comes from: HISTORIC, RANDOM, CHROMA or SHOWN."""
        return self._skin()[1]

    @property
    def has_shared_mods(self) -> bool:
        """Whether a mod that is for no champion is selected: a map, a font..."""
        return bool(self.map_mod or self.font_mod or self.announcer_mod or self.other_mods)


def read_selection(state) -> Selection:
    """The selection in *state* now. No change made together
    (SharedState.update_selection) is seen in part."""
    lock = getattr(state, "selection_lock", None)
    with lock if lock is not None else nullcontext():
        def field(name, default=None):
            return getattr(state, name, default)

        others = field("selected_other_mods")
        if not others:
            single = field("selected_other_mod")  # an older state held one
            others = [single] if single else []
        return Selection(
            champion_id=field("locked_champ_id") or field("hovered_champ_id"),
            shown_skin_id=_to_int(field("last_hovered_skin_id")),
            chroma_id=_to_int(field("selected_chroma_id")),
            historic=bool(field("historic_mode_active", False)),
            historic_value=field("historic_skin_id"),
            random=bool(field("random_mode_active", False)),
            random_skin_id=_to_int(field("random_skin_id")),
            owned_skin_ids=frozenset(field("owned_skin_ids") or ()),
            game_mode=field("current_game_mode"),
            custom_mod=field("selected_custom_mod") or None,
            map_mod=field("selected_map_mod") or None,
            font_mod=field("selected_font_mod") or None,
            announcer_mod=field("selected_announcer_mod") or None,
            other_mods=tuple(others),
        )
