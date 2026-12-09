#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Mod Historic utilities: persist and read last selected mods (map, font, announcer, other).
File format: mod_historic.json with shape:
{
  "maps": {"<map id>": "<relative_path>", ...},   // one map mod per map
  "font": "<relative_path>",
  "announcer": "<relative_path>",
  // Category mods (multi-select, stored per category)
  "ui": ["ui/<relative_path>", ...],
  "voiceover": ["voiceover/<relative_path>", ...],
  "loading_screen": ["loading_screen/<relative_path>", ...],
  "vfx": ["vfx/<relative_path>", ...],
  "sfx": ["sfx/<relative_path>", ...],
  "others": ["others/<relative_path>", ...]

  // Legacy (backward compat):
  // "map": "<relative_path>"   (one map mod, before each had a map)
  // "other": "<relative_path>" | ["<relative_path>", ...]
}
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Dict, Optional, Union, List, Iterable

from utils.core.atomic_file import atomic_write
from utils.core.logging import get_logger
from utils.core.paths import get_user_data_dir

log = get_logger()

# Read-modify-write cycles run from several threads (injection, UI, Pengu bridge)
_write_lock = threading.RLock()


def _write_json(path: Path, data: dict) -> None:
    with atomic_write(path) as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# The map mod remembered for each map: {"11": relative path}
_MAPS_KEY = "maps"

_CATEGORY_KEYS = (
    "ui",
    "voiceover",
    "loading_screen",
    "vfx",
    "sfx",
    "others",
)


def _infer_category_from_relative_path(rel_path: str) -> str:
    p = str(rel_path).replace("\\", "/").lstrip("/")
    first = (p.split("/", 1)[0] if "/" in p else p).strip().lower()
    return first if first in _CATEGORY_KEYS else "others"


def _as_list(value: Union[str, List[str], None]) -> List[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v) for v in value if isinstance(v, str)]
    if isinstance(value, str):
        return [value]
    return []


def _dedupe_keep_order(items: Iterable[str]) -> List[str]:
    out: List[str] = []
    seen = set()
    for item in items:
        if not isinstance(item, str):
            continue
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _mod_historic_file_path() -> Path:
    data_dir = get_user_data_dir()
    return data_dir / "mod_historic.json"


def _load_mod_historic(strict: bool = False) -> Dict[str, Union[str, List[str]]]:
    # strict: raise when the file exists but cannot be read (OSError), so a
    # writer never replaces a healthy file with a map built from nothing
    try:
        p = _mod_historic_file_path()
        if not p.exists():
            return {}
        with p.open("r", encoding="utf-8") as f:
            raw = f.read()
        if not raw.strip():
            return {}
        data = json.loads(raw)
        if isinstance(data, dict):
            result: Dict[str, Union[str, List[str]]] = {}

            # Single-select types
            for k in ("map", "font", "announcer"):
                v = data.get(k)
                if isinstance(v, str):
                    result[k] = v
            # One map mod per map
            maps = data.get(_MAPS_KEY)
            if isinstance(maps, dict):
                picks = {str(k): v for k, v in maps.items() if isinstance(v, str) and v and str(k).isdigit()}
                if picks:
                    result[_MAPS_KEY] = picks  # type: ignore[assignment]

            # New per-category lists (string accepted as convenience)
            any_new_category_key = False
            for cat in _CATEGORY_KEYS:
                v = data.get(cat)
                if isinstance(v, str) or isinstance(v, list):
                    items = _as_list(v)
                    if items:
                        result[cat] = _dedupe_keep_order(items)
                        any_new_category_key = True
                    else:
                        result[cat] = []
                else:
                    result[cat] = []

            # Legacy "other" -> merge into inferred categories
            legacy_items = _as_list(data.get("other"))
            has_legacy_other = bool(legacy_items)
            for item in legacy_items:
                cat = _infer_category_from_relative_path(item)
                existing = result.get(cat, [])
                if not isinstance(existing, list):
                    existing = []
                result[cat] = _dedupe_keep_order([*existing, item])

            # Best-effort migration: legacy-only "other" and no new category keys
            if has_legacy_other and not any_new_category_key:
                try:
                    compact: Dict[str, Union[str, List[str]]] = {}
                    for k in ("map", "font", "announcer"):
                        if isinstance(result.get(k), str):
                            compact[k] = result[k]  # type: ignore[assignment]
                    if _MAPS_KEY in result:
                        compact[_MAPS_KEY] = result[_MAPS_KEY]
                    for cat in _CATEGORY_KEYS:
                        items = result.get(cat, [])
                        if isinstance(items, list) and items:
                            compact[cat] = items
                    with _write_lock:
                        _write_json(p, compact)
                except Exception as e:
                    log.warning(f"[HISTORIC] Could not migrate legacy mod history: {e}")

            # Return compact (drop empty category lists)
            out: Dict[str, Union[str, List[str]]] = {}
            for k in ("map", "font", "announcer", _MAPS_KEY):
                if k in result:
                    out[k] = result[k]
            for cat in _CATEGORY_KEYS:
                items = result.get(cat, [])
                if isinstance(items, list) and items:
                    out[cat] = items
            return out
        return {}
    except Exception as e:
        if strict and isinstance(e, OSError):
            raise
        log.warning(f"[HISTORIC] Could not read the saved mods: {e}")
        return {}


def load_mod_historic() -> Dict[str, Union[str, List[str]]]:
    """Load the mod historic mapping. Returns empty dict if missing or invalid.

    Normalized shape returned:
      - "map"/"font"/"announcer": string
      - category keys ("ui"/"voiceover"/"loading_screen"/"vfx"/"sfx"/"others"): list[str]

    Also supports legacy "other" (string or list) and will merge it into category keys.
    If the file is legacy-only, this function will best-effort migrate it to the new shape.
    """
    return _load_mod_historic()


def get_historic_mod(mod_type: str) -> Union[Optional[str], Optional[List[str]]]:
    """Get historic mod for a specific type.

    - "map"/"font"/"announcer": returns str|None
    - category keys ("ui"/"voiceover"/"loading_screen"/"vfx"/"sfx"/"others"): returns list[str]|None
    - legacy "other": returns combined list across category keys (best-effort compat)
    """
    m = load_mod_historic()
    value = m.get(mod_type)
    if mod_type in _CATEGORY_KEYS:
        if isinstance(value, list) and value:
            return value
        return None
    if mod_type == "other":
        combined: List[str] = []
        for cat in _CATEGORY_KEYS:
            v = m.get(cat)
            if isinstance(v, list):
                combined.extend(v)
        combined = _dedupe_keep_order(combined)
        return combined if combined else None
    # Other types return string or None
    return value if isinstance(value, str) else None


def write_historic_mod(mod_type: str, relative_path: Union[str, List[str]]) -> None:
    """Write or overwrite the entry for the mod type.
    
    Args:
        mod_type: "map"/"font"/"announcer" or a category key (ui/voiceover/loading_screen/vfx/sfx/others).
        relative_path: For category keys, can be a list of relative paths. For single-select keys, must be a string.
    """
    with _write_lock:
        _write_historic_mod_locked(mod_type, relative_path)


def _write_historic_mod_locked(mod_type: str, relative_path: Union[str, List[str]]) -> None:
    p = _mod_historic_file_path()
    try:
        m = _load_mod_historic(strict=True)
    except Exception as e:
        log.warning(f"[HISTORIC] Could not save {mod_type} mod history, the saved file is unreadable: {e}")
        return

    # Normalize legacy "other" writes into per-category keys
    if mod_type == "other":
        items = _as_list(relative_path)
        grouped: Dict[str, List[str]] = {cat: [] for cat in _CATEGORY_KEYS}
        for item in items:
            cat = _infer_category_from_relative_path(item)
            grouped[cat].append(item)
        for cat, paths in grouped.items():
            if paths:
                m[cat] = _dedupe_keep_order(paths)
            else:
                m.pop(cat, None)
        # Avoid writing legacy key
        if "other" in m:
            del m["other"]
    elif mod_type in _CATEGORY_KEYS:
        items = _as_list(relative_path)
        if items:
            m[mod_type] = _dedupe_keep_order(items)
        else:
            if mod_type in m:
                del m[mod_type]
    else:
        # Single-select types (string)
        if isinstance(relative_path, list):
            m[mod_type] = str(relative_path[0]) if relative_path else ""
        else:
            m[mod_type] = str(relative_path)
    
    try:
        _write_json(p, m)
    except Exception as e:
        log.warning(f"[HISTORIC] Could not save {mod_type} mod history: {e}")


def rename_mod_paths(renamed: Dict[str, str]) -> int:
    """Point the saved mods at their new paths ({old relative path: new},
    compared as Windows compares paths). Returns how many changed. Raises
    when the file cannot be written: it then holds what it held."""
    wanted = {old.replace("\\", "/").casefold(): new for old, new in renamed.items()}
    if not wanted:
        return 0

    def rename(path: str) -> str:
        return wanted.get(str(path).replace("\\", "/").casefold(), path)

    with _write_lock:
        m = _load_mod_historic(strict=True)
        changed = 0
        for key, value in list(m.items()):
            if isinstance(value, dict):
                new_value = {k: rename(v) for k, v in value.items()}
            else:
                new_value = [rename(item) for item in value] if isinstance(value, list) else rename(value)
            if new_value != value:
                m[key] = new_value
                changed += 1
        if changed:
            _write_json(_mod_historic_file_path(), m)
    return changed


def get_historic_map_mods() -> Dict[int, str]:
    """The map mod remembered for each map: {map id: relative path}."""
    picks = load_mod_historic().get(_MAPS_KEY)
    return {int(k): v for k, v in picks.items()} if isinstance(picks, dict) else {}


def write_historic_map_mod(map_id: int, relative_path: str) -> None:
    """Remember *relative_path* as the map mod of *map_id*. The one map mod an
    older Rose remembered for every map ("map") is dropped: each has its map now."""
    with _write_lock:
        try:
            m = _load_mod_historic(strict=True)
        except Exception as e:
            log.warning(f"[HISTORIC] Could not save the map mod history, the saved file is unreadable: {e}")
            return
        picks = dict(m.get(_MAPS_KEY) or {}) if isinstance(m.get(_MAPS_KEY), dict) else {}
        picks[str(int(map_id))] = str(relative_path)
        m[_MAPS_KEY] = picks  # type: ignore[assignment]
        m.pop("map", None)
        try:
            _write_json(_mod_historic_file_path(), m)
        except Exception as e:
            log.warning(f"[HISTORIC] Could not save the map mod history: {e}")


def clear_historic_map_mod(map_id: int) -> None:
    """Forget the map mod of *map_id* (and the one an older Rose remembered for every map)."""
    with _write_lock:
        try:
            m = _load_mod_historic(strict=True)
        except Exception as e:
            log.warning(f"[HISTORIC] Could not clear the map mod history, the saved file is unreadable: {e}")
            return
        picks = dict(m.get(_MAPS_KEY) or {}) if isinstance(m.get(_MAPS_KEY), dict) else {}
        had = picks.pop(str(int(map_id)), None) is not None or "map" in m
        if picks:
            m[_MAPS_KEY] = picks  # type: ignore[assignment]
        else:
            m.pop(_MAPS_KEY, None)
        m.pop("map", None)
        if had:
            try:
                _write_json(_mod_historic_file_path(), m)
            except Exception as e:
                log.warning(f"[HISTORIC] Could not clear the map mod history: {e}")


def clear_historic_mod(mod_type: str) -> None:
    """Clear the historic entry for a specific mod type.
    
    Args:
        mod_type: One of "map", "font", "announcer", "other"
    """
    with _write_lock:
        _clear_historic_mod_locked(mod_type)


def _clear_historic_mod_locked(mod_type: str) -> None:
    p = _mod_historic_file_path()
    try:
        m = _load_mod_historic(strict=True)
    except Exception as e:
        log.warning(f"[HISTORIC] Could not clear {mod_type} mod history, the saved file is unreadable: {e}")
        return
    if mod_type == "other":
        # Backward compat: clear all category keys
        changed = False
        for cat in _CATEGORY_KEYS:
            if cat in m:
                del m[cat]
                changed = True
        if "other" in m:
            del m["other"]
            changed = True
        if not changed:
            return
    else:
        if mod_type not in m:
            return
        del m[mod_type]

    try:
        _write_json(p, m)
    except Exception as e:
        log.warning(f"[HISTORIC] Could not clear {mod_type} mod history: {e}")

