#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
What goes into the game for a selection (state.core.selection).

The patch built ahead and the injection at the threshold both ask here: which
skin archive goes in (skin_plan), and which remembered mods join the selection
(with_remembered_mods). The patch built ahead only serves when both answer the
same.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import List, Optional, Set, Tuple

from state.core.selection import CHROMA, SHOWN, Selection
from utils.core.logging import get_logger
from utils.core.utilities import get_champion_id_from_skin_id, is_chroma_id, is_default_skin, is_selectable_owned

log = get_logger()


def chroma_map_of(skin_scraper) -> Optional[dict]:
    """The champion's chromas (chroma ID -> its data), when they are known."""
    return getattr(getattr(skin_scraper, "cache", None), "chroma_id_map", None)


# -- the skin

def injection_name(selection: Selection, chroma_map: Optional[dict]) -> Optional[str]:
    """The skin's archive in the library, "skin_<ID>" or "chroma_<ID>"; None
    when no skin is known yet."""
    mod_path = selection.historic_mod_path
    if mod_path:
        # skins/<skin ID>/<mod>: the skin the remembered mod is stored for
        parts = mod_path.replace("\\", "/").split("/")
        if len(parts) >= 2 and parts[0] == "skins" and parts[1].isdigit():
            return f"skin_{int(parts[1])}"
        log.warning(f"[HISTORIC] Unexpected custom mod path: {mod_path}")
        return f"skin_{selection.champion_id * 1000}" if selection.champion_id else None
    skin_id = selection.skin_id
    if not skin_id:
        return None
    if selection.skin_from in (SHOWN, CHROMA):
        chroma = is_chroma_id(skin_id, chroma_map)
    else:
        chroma = bool(chroma_map) and skin_id in chroma_map
    return f"{'chroma' if chroma else 'skin'}_{skin_id}"


def skin_matches_champion(skin_id: Optional[int], champion_id: Optional[int]) -> bool:
    """Return whether a skin ID belongs to the locked champion."""
    if skin_id is None or champion_id is None:
        return True
    try:
        return int(skin_id) // 1000 == int(champion_id)
    except (TypeError, ValueError):
        return False


def is_of_its_champion(selection: Selection) -> bool:
    """Whether the skin is the champion's: right after a champion swap, the
    skin known is still the other champion's."""
    skin_id = selection.skin_id if selection.historic or selection.random else selection.shown_skin_id
    return skin_matches_champion(skin_id, selection.champion_id)


def custom_skin_carrier(custom_mod: dict, champion_id: Optional[int] = None,
                        chroma_id: Optional[int] = None) -> Optional[str]:
    """Return the skin archive used as a carrier for a custom mod.

    Custom mods targeting a non-base skin need that skin's archive
    injected as well. If a chroma is selected, its own archive is the
    carrier because chroma archives contain color-specific assets. The
    archive is then forced onto skin0 by the injection path, allowing the
    custom mod to replace the target skin's assets even when the account
    does not own it.
    """
    try:
        target_skin_id = int(custom_mod.get("skin_id"))
        champion_id = int(custom_mod.get("champion_id") or champion_id)
    except (TypeError, ValueError):
        return None
    if target_skin_id <= 0:
        return None

    carrier_id, kind = target_skin_id, "skin"
    # Regular chroma IDs are stored as the target skin ID plus a small
    # offset, for example 161004 -> 161005.
    if chroma_id and target_skin_id <= chroma_id < target_skin_id + 100:
        carrier_id, kind = chroma_id, "chroma"
    if carrier_id == champion_id * 1000:
        return None
    return f"{kind}_{carrier_id}"


@dataclass(frozen=True)
class SkinPlan:
    """What a selection does for the player's own skin."""

    archive: Optional[str] = None  # the library's archive that goes in
    force_owned: Optional[int] = None  # the owned skin the client is told to show


def skin_plan(selection: Selection, chroma_map: Optional[dict]) -> SkinPlan:
    """The skin part of the injection for *selection*, its remembered mods
    included (with_remembered_mods)."""
    skin_id, shown, owned = selection.skin_id, selection.shown_skin_id, selection.owned_skin_ids
    # A chroma bought without its skin is owned but refused by the client: it
    # is injected like a skin that is not owned
    selectable = skin_id is not None and is_selectable_owned(skin_id, owned, chroma_map)

    if selection.custom_mod:
        if selectable or shown in owned:
            # The mod goes on the real skin: a carrier would move it to the
            # default skin's files, which an owned skin does not use
            return SkinPlan(force_owned=skin_id)
        return SkinPlan(archive=custom_skin_carrier(
            selection.custom_mod, selection.champion_id, selection.chroma_id))

    name = injection_name(selection, chroma_map)
    if not skin_id or is_default_skin(skin_id):
        # Historic mode remembers a custom mod that is not there any more: the
        # skin it was made for goes in, unless other mods are selected
        if selection.historic_mod_path and not selection.has_shared_mods and name \
                and not is_default_skin(int(name.split("_", 1)[1])):
            return SkinPlan(archive=name)
        return SkinPlan()
    if selection.has_shared_mods:
        return SkinPlan(force_owned=skin_id) if selectable else SkinPlan(archive=name)
    if selectable or (shown in owned and shown < skin_id < shown + 100):
        # The client shows it; its archive goes in too, for a client that refuses
        return SkinPlan(archive=name, force_owned=skin_id)
    return SkinPlan(archive=name)


# -- the mods remembered from earlier games

def compatible_skin_ids(skin_id, chroma_map: Optional[dict]) -> Set[int]:
    """Return a requested skin plus its explicitly known chroma base."""
    try:
        requested = int(skin_id)
    except (TypeError, ValueError):
        return set()

    compatible = {requested}
    if chroma_map and requested in chroma_map:
        try:
            compatible.add(int(chroma_map[requested]["skinId"]))
        except (KeyError, TypeError, ValueError):
            pass
    return compatible


def target_skin_ids_of(entry) -> Set[int]:
    """The skins a stored custom mod is for."""
    try:
        return {int(value) for value in getattr(entry, "target_skin_ids", ()) or () if int(value) > 0}
    except (AttributeError, TypeError, ValueError):
        try:
            return {int(entry.skin_id)}
        except (AttributeError, TypeError, ValueError):
            return set()


def remembered_custom_mod(selection: Selection, chroma_map: Optional[dict], quiet: bool = False) -> Optional[dict]:
    """The custom mod remembered for this champion, as a selection
    (SharedState.selected_custom_mod), or None. Only one that affects the
    current skin (any while Historic mode is on). *quiet*: nothing is said
    (asked ahead, each time the selection changes)."""
    def say(level, text):
        if not quiet:
            level(text)

    champion_id, current = selection.champion_id, selection.skin_id
    try:
        from injection.mods.storage import ModStorageService
        from utils.core.historic import (
            get_custom_mod_path,
            get_historic_skin_for_champion,
            get_historic_target_for_champion,
            is_custom_mod_path,
        )

        value = get_historic_skin_for_champion(champion_id) if champion_id else None
        if not value or not is_custom_mod_path(value):
            return None
        path = get_custom_mod_path(value)
        saved = ModStorageService().saved_mod(path)
        if saved is not None and (
            saved.storage_id is None or get_champion_id_from_skin_id(saved.storage_id) != champion_id
        ):
            saved = None
        targets = target_skin_ids_of(saved) if saved is not None else set()
        affects = current is not None and bool(targets & compatible_skin_ids(current, chroma_map))
        if not selection.historic and not affects:
            say(log.info, "[HISTORIC] Saved custom mod does not affect "
                          f"current skin {current}; historic auto-selection skipped")
            return None
        if saved is None:
            say(log.warning, f"[HISTORIC] Saved custom mod not found in storage: {path}")
            return None
        if not saved.source.available:
            say(log.warning, f"[HISTORIC] Saved custom mod file not found (mod may have been deleted): {path}")
            return None

        target = current
        last_target = get_historic_target_for_champion(int(champion_id))
        if last_target in targets:
            target = int(last_target)
        elif not affects:
            target = min(targets, default=int(champion_id) * 1000)
        return {
            "skin_id": int(target),
            "storage_skin_id": saved.storage_id,
            "target_skin_ids": sorted(targets),
            "champion_id": champion_id,
            "mod_name": saved.name,
            "display_name": saved.display_name,
            "relative_path": saved.identity,
            "source": saved.source,
        }
    except Exception as e:  # noqa: BLE001 - the game is played without it
        say(log.warning, f"[HISTORIC] Could not look up the saved custom mod: {e}")
        log.debug("[HISTORIC] Traceback:", exc_info=True)
        return None


def find_remembered_mod(mod_storage, category: str, path) -> Optional[dict]:
    """A saved mod of *category* (mod_historic.json) as it is selected
    (mod_name, relative_path: its identity, and source: where
    the injection takes it from), or None when the mods storage has none
    by that path, which may be one it had before
    (ModStorageService.saved_mod). Its source may not be available."""
    mod = mod_storage.saved_mod(str(path))
    if mod is None or mod.kind != category:
        return None
    return {"mod_name": mod.name, "relative_path": mod.identity, "source": mod.source}


def _other_mod_paths(remembered: dict) -> list:
    """The saved category mods (ui/voiceover/loading_screen/vfx/sfx/others), each once.

    Before #379 every category write also listed its paths under "others", so
    an existing history names "vfx/X" under both "vfx" and "others"."""
    paths, seen = [], set()
    for category in ("ui", "voiceover", "loading_screen", "vfx", "sfx", "others"):
        value = remembered.get(category)
        for path in value if isinstance(value, list) else [value] if isinstance(value, str) else []:
            key = str(path).replace("\\", "/").strip("/").lower()
            if key and key not in seen:
                seen.add(key)
                paths.append(path)
    return paths


def _other_mod_category(mod_storage, path) -> str:
    """The storage category of a saved category mod, from its first path segment."""
    path = str(path).replace("\\", "/").lstrip("/")
    category = path.split("/", 1)[0].strip().lower()
    allowed = {
        mod_storage.CATEGORY_UI,
        mod_storage.CATEGORY_VOICEOVER,
        mod_storage.CATEGORY_LOADING_SCREEN,
        mod_storage.CATEGORY_VFX,
        mod_storage.CATEGORY_SFX,
        mod_storage.CATEGORY_OTHERS,
    }
    return category if category in allowed else mod_storage.CATEGORY_OTHERS


@dataclass(frozen=True)
class Forgotten:
    """What the history of the mods names that is not there any more."""

    types: List[str] = field(default_factory=list)  # "map", "font", "announcer"
    others_kept: Optional[List[str]] = None  # the other mods left, when some are gone


def with_remembered_mods(selection: Selection, chroma_map: Optional[dict], categories: bool = True,
                         quiet: bool = False) -> Tuple[Selection, Forgotten]:
    """*selection* with the mods remembered from earlier games where the player
    picked none, so the Custom mods menu need not be opened: the champion's
    custom skin (utils.core.historic), and with *categories* the map, font,
    announcer and other mods (utils.core.mod_historic).

    Changes neither the shared state nor the history: what the history names in
    vain is given back.
    """
    if not selection.custom_mod:
        custom_mod = remembered_custom_mod(selection, chroma_map, quiet)
        if custom_mod:
            selection = replace(selection, custom_mod=custom_mod)
            if not quiet:
                log.info(f"[HISTORIC] Auto-selected saved custom mod: {custom_mod['mod_name']} "
                         f"(targets {custom_mod['target_skin_ids']})")
    forgotten = Forgotten()
    if not categories:
        return selection, forgotten
    try:
        from utils.core.mod_historic import load_mod_historic

        remembered = load_mod_historic()
        singles = [(kind, attribute, remembered.get(kind)) for kind, attribute in (
            ("map", "CATEGORY_MAPS"), ("font", "CATEGORY_FONTS"), ("announcer", "CATEGORY_ANNOUNCERS"))
            if remembered.get(kind) and not getattr(selection, f"{kind}_mod")]
        others = _other_mod_paths(remembered) if not selection.other_mods else []
        if not singles and not others:
            return selection, forgotten

        from injection.mods.storage import ModStorageService

        mod_storage = ModStorageService()

        unread = []  # not known to be gone: the history keeps them

        def find(category: str, path) -> Optional[dict]:
            try:
                return find_remembered_mod(mod_storage, category, path)
            except Exception as e:  # noqa: BLE001 - only this one is left out
                log.warning(f"[HISTORIC] Could not look up the saved mod {path}: {e}")
                unread.append(str(path))
                return None

        found = {}
        for kind, attribute, path in singles:
            mod = find(getattr(mod_storage, attribute), path)
            if mod is None:
                log.debug(f"[HISTORIC] Historic {kind} mod not found in storage: {path}")
            elif not mod["source"].available:
                forgotten.types.append(kind)
            else:
                found[f"{kind}_mod"] = mod
        unread.clear()
        mods = [find(_other_mod_category(mod_storage, path), path) for path in others]
        mods = [mod for mod in mods if mod is not None and mod["source"].available]
        if mods:
            found["other_mods"] = tuple(mods)
        if len(mods) + len(unread) != len(others):
            forgotten = replace(forgotten, others_kept=[mod["relative_path"] for mod in mods] + unread)
        if found and not quiet:
            names = [mod["mod_name"] for value in found.values()
                     for mod in (value if isinstance(value, tuple) else (value,))]
            log.info(f"[HISTORIC] Auto-selected saved mods: {', '.join(names)}")
        selection = replace(selection, **found)
    except Exception as e:  # noqa: BLE001 - the game is played without them
        log.warning(f"[HISTORIC] Failed to auto-select historic mods: {e}")
        log.debug("[HISTORIC] Traceback:", exc_info=True)
    return selection, forgotten
