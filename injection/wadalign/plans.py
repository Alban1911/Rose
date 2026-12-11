"""Each package's placement, kept: what it writes and the slots it takes.

Placing a big custom skin takes seconds (hundreds of files to host and BINs
to repoint); placing it again gives the same bytes. A plan is that result: the
aligned chunks a package writes, and the borrowed slots and game files it
takes. A build reuses it when none of those were taken by an earlier package
of the same build. A plan is valid for the game version it was made on, and
while every slot it writes is the slot it was made on: a small patch between
two versions, which changes a few files of a WAD, leaves the plans that write
none of them as they are (PlanCache._fits).

Plans live in memory, and on disk when given a folder, so the first build of
a package can happen long before the game: when the mod is added, or at
startup (PatchStore still checks every slot against the game before writing).
"""
from __future__ import annotations

import hashlib
import json
import os
import struct
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from utils.core.logging import get_logger

log = get_logger()

_MAGIC = b"RWPL1"
_MEMORY_LIMIT = 512 * 1024 * 1024
_DISK_LIMIT = 2 * 1024 * 1024 * 1024


@dataclass
class Plan:
    chunks: List[Tuple[str, dict, bytes]]  # (game WAD, slot, aligned chunk)
    used_pool: Set[int]  # borrowed Global slots (path hashes)
    used_slots: Set[Tuple[str, int]]  # (WAD key, path hash) of the game files it replaces
    tables: Dict[str, str]  # game WAD -> its table's id when planned
    # A group's (PatchBuilder.add_base): which of its packages were placed, and
    # the map's BIN as they leave it (attachment), for the packages after them
    meta: Dict[str, object] = field(default_factory=dict)
    attachment: bytes = b""

    @property
    def size(self) -> int:
        return sum(len(c) for _w, _s, c in self.chunks) + len(self.attachment)


# The placement rules' version: a change to how packages are placed gives every
# package a new key, so no placement made by the older rules is used again
RULES = 12
# The skin rules' own version, for Rose's skin packages (named by their skin
# or chroma ID): their placements alone are made again when it changes. 2:
# Rose 1.6.2 placed some of them by the general mod rules (Viego, Jinx...). 3:
# a sub-character's BIN goes in the map's copy of it too (Malzahar's Voidling)
SKIN_RULES = 3
# The rules' version for packages with files in the interface's WADs
# (mods.has_interface_wads): their placements alone are made again when it
# changes. 1: an interface BIN is no longer put in borrowed slots in parts (a
# cursor or health bars mod placed that way crashed the game)
UI_RULES = 1


_VERSIONS: Dict[str, Tuple[int, str]] = {}


def game_version(final_dir: Path) -> str:
    """The version of the game whose files these are ("16.24"), as the game
    states it next to its DATA folder; "" when it cannot be read. The small
    patches between two versions keep it."""
    path = Path(final_dir).parent.parent / "content-metadata.json"
    try:
        stamp = path.stat().st_mtime_ns
        known = _VERSIONS.get(str(path))
        if known and known[0] == stamp:
            return known[1]
        text = str(json.loads(path.read_text(encoding="utf-8")).get("version") or "")
        version = ".".join(text.split("+")[0].split(".")[:2]) if text.count(".") >= 1 else ""
        _VERSIONS[str(path)] = (stamp, version)
        return version
    except (OSError, ValueError, AttributeError):
        return ""


def _wad_key(wad: str) -> str:
    return os.path.normcase(os.path.abspath(wad))


def package_key(path: Path, map_id: Optional[int]) -> Optional[str]:
    """The key of a package's plans: the file (its size and time: the
    injection's link to a stored file shares both, under another name), the
    map and the placement rules."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    text = f"{st.st_size}|{st.st_mtime_ns}|{map_id}|rules{RULES}"
    if Path(path).stem.isdigit():
        text += f"|skin{SKIN_RULES}"
    from .mods import has_interface_wads

    if has_interface_wads(path):
        text += f"|ui{UI_RULES}"
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:24]


# How many more placements a package keeps than its own: those made around
# other packages, per state of the map's BIN
VARIANTS = 4


def variant_keys(key: str, tag: str) -> List[str]:
    """The keys of a package's other placements than its own (*key*), made
    from the state *tag* of the map's BIN ("" for the game's own): around
    other packages, or editing the map's BIN. Each is used whenever its slots
    are free."""
    return [hashlib.sha1(f"{key}#{tag}#{n}".encode()).hexdigest()[:24] for n in range(VARIANTS)]


def package_keys(path: Path, map_id: Optional[int]) -> List[str]:
    """The keys a package's plan is kept under: for this map, then for any map.
    A placement the map played no part in (a custom skin's: its champion's
    WADs, Global, the fonts) is the same on every map and kept for them all;
    one that used the map (a file of its WADs, a slot it lends) is kept for
    that map only. Without it, the first game on another map placed every
    package again, in a champion select too short for it."""
    keys = [package_key(path, map_id), package_key(path, None)]
    return list(dict.fromkeys(k for k in keys if k))


class PlanCache:
    """Plans by package key, in memory and in *folder* (None: memory only)."""

    def __init__(self, folder: Optional[Path], final_dir: Path):
        self.folder = Path(folder) if folder else None
        self.final_dir = Path(final_dir)
        self._memory: "OrderedDict[str, Plan]" = OrderedDict()
        self._lock = threading.Lock()
        self._slot_maps: Dict[Tuple[str, str], Tuple[dict, dict]] = {}  # of the WADs updated since a plan was made

    # -- reading

    def get(self, key: str, table_id: Callable[[str], str]) -> Optional[Plan]:
        """The plan of *key*, if it still fits the game's files (_fits): its
        slots as they are now, where a small patch moved them."""
        with self._lock:
            plan = self._memory.get(key)
            if plan is not None:
                self._memory.move_to_end(key)
        if plan is None:
            plan = self._load(key)
        if plan is None:
            return None
        try:
            now = self._fits(plan.tables, [(w, s) for w, s, _c in plan.chunks], plan.meta, table_id)
            if now is None:
                self.drop(key)
                return None
            if any(table_id(wad) != tid for wad, tid in plan.tables.items()):
                # A WAD was updated around its slots: they are read from its table of now
                plan = Plan([(w, now.get((_wad_key(w), s["off"]), s), c) for w, s, c in plan.chunks],
                            plan.used_pool, plan.used_slots, {w: table_id(w) for w in plan.tables},
                            plan.meta, plan.attachment)
        except OSError:
            return None
        self._remember(key, plan)
        return plan

    def _fits(self, tables: Dict[str, str], slots: List[Tuple[str, dict]], meta: Dict[str, object],
              table_id: Callable[[str], str]) -> Optional[Dict[Tuple[str, int], dict]]:
        """Whether a plan still fits the game's files: None when it does not,
        else the slots a patch moved ({(WAD, the offset it had): the slot now}).

        It fits the game version it was made on. Within a version (the small
        patches the game gets between two), a WAD whose table changed leaves
        the plan as it is when every slot the plan writes there is still the
        slot it was made on: the same bytes of the game (its checksum and
        sizes), at its place or moved. The game changed other files, which the
        plan does not write. A plan that keeps the map's BIN as it leaves it
        was made from the game's BIN: not after the map's WAD changed."""
        made_on, version = (meta or {}).get("game"), game_version(self.final_dir)
        if made_on and version and made_on != version:
            return None
        changed = {_wad_key(wad) for wad, tid in tables.items() if table_id(wad) != tid}
        if not changed:
            return {}
        map_wad = (meta or {}).get("map_wad")
        if map_wad and _wad_key(self._abs(str(map_wad))) in changed:
            return None
        moved: Dict[Tuple[str, int], dict] = {}
        for wad, slot in slots:
            if _wad_key(wad) not in changed:
                continue
            entry = self._slot_now(wad, table_id(wad), slot)
            if entry is None:
                return None
            moved[(_wad_key(wad), slot["off"])] = entry
        return moved

    def _slot_now(self, wad: str, table: str, slot: dict) -> Optional[dict]:
        """The slot of *wad*'s table of now that is the slot a plan was made
        on, or None: the same bytes, that no other file shares."""
        from .wad import cached_toc

        key = (_wad_key(wad), table)
        with self._lock:
            maps = self._slot_maps.get(key)
        if maps is None:
            by_off: Dict[int, List[dict]] = {}
            by_content: Dict[Tuple, List[dict]] = {}
            for entry in cached_toc(wad).values():
                by_off.setdefault(entry["off"], []).append(entry)
                by_content.setdefault((entry["ck"], entry["csz"], entry["usz"], entry["type"]), []).append(entry)
            maps = (by_off, by_content)
            with self._lock:
                if len(self._slot_maps) > 16:
                    self._slot_maps.clear()
                self._slot_maps[key] = maps
        content = (slot["ck"], slot["csz"], slot["usz"], slot["type"])
        same = maps[1].get(content, [])
        if len(same) != 1 or bool(same[0].get("dup")) != bool(slot.get("dup")):
            return None  # changed, gone, or bytes two files share now: not written
        if len(maps[0].get(same[0]["off"], [])) != 1:
            return None
        return same[0]

    def _load(self, key: str) -> Optional[Plan]:
        if self.folder is None:
            return None
        path = self.folder / f"{key}.plan"
        try:
            data = path.read_bytes()
        except OSError:
            return None
        try:
            if data[:5] != _MAGIC:
                raise ValueError("not a plan")
            n = struct.unpack_from("<I", data, 5)[0]
            head = json.loads(data[9:9 + n].decode("utf-8"))
            pos = 9 + n
            chunks = []
            for rel, slot, size in head["chunks"]:
                chunks.append((self._abs(rel), slot, data[pos:pos + size]))
                pos += size
            from .build import _wkey
            attachment = data[pos:pos + int(head.get("attachment", 0))]
            return Plan(chunks, set(head["pool"]),
                        {(_wkey(self._abs(rel)), ph) for rel, ph in head["slots"]},
                        {self._abs(rel): tid for rel, tid in head["tables"].items()},
                        dict(head.get("meta") or {}), attachment)
        except (ValueError, KeyError, TypeError, struct.error) as e:
            log.debug(f"[WADALIGN] Unreadable plan {path.name}: {e}")
            return None

    # -- writing

    def put(self, key: str, plan: Plan) -> None:
        version = game_version(self.final_dir)
        if version:
            plan.meta.setdefault("game", version)
        self._remember(key, plan)
        if self.folder is None:
            return
        try:
            rel_of = {w: self._rel(w) for w in plan.tables}
            for w, _s, _c in plan.chunks:
                rel_of.setdefault(w, self._rel(w))
            from .build import _wkey
            rel_of_key = {_wkey(w): r for w, r in rel_of.items()}
            head = {
                "chunks": [(rel_of[w], s, len(c)) for w, s, c in plan.chunks],
                "pool": sorted(plan.used_pool),
                "slots": [(rel_of_key[wk], ph) for wk, ph in plan.used_slots if wk in rel_of_key],
                "tables": {rel_of[w]: tid for w, tid in plan.tables.items()},
                "meta": plan.meta,
                "attachment": len(plan.attachment),
            }
            raw = json.dumps(head).encode("utf-8")
            self.folder.mkdir(parents=True, exist_ok=True)
            path = self.folder / f"{key}.plan"
            tmp = path.with_suffix(".tmp")
            with open(tmp, "wb") as f:
                f.write(_MAGIC + struct.pack("<I", len(raw)) + raw)
                for _w, _s, c in plan.chunks:
                    f.write(c)
                f.write(plan.attachment)
            os.replace(tmp, path)
            self._trim_disk()
        except (OSError, KeyError, ValueError) as e:
            log.debug(f"[WADALIGN] Could not save a plan: {e}")

    def oldest(self, keys: List[str]) -> str:
        """Of *keys*, the one whose placement was kept the longest ago (the
        first when none is on disk): the one a new placement replaces."""
        def age(key: str) -> float:
            try:
                return (self.folder / f"{key}.plan").stat().st_mtime if self.folder is not None else 0.0
            except OSError:
                return 0.0
        return min(keys, key=age)

    def drop(self, key: str) -> None:
        with self._lock:
            self._memory.pop(key, None)
        if self.folder is not None:
            try:
                (self.folder / f"{key}.plan").unlink(missing_ok=True)
            except OSError:
                pass

    def _remember(self, key: str, plan: Plan) -> None:
        with self._lock:
            self._memory[key] = plan
            self._memory.move_to_end(key)
            total = sum(p.size for p in self._memory.values())
            while total > _MEMORY_LIMIT and len(self._memory) > 1:
                _k, old = self._memory.popitem(last=False)
                total -= old.size

    def _trim_disk(self) -> None:
        files = sorted(self.folder.glob("*.plan"), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        while total > _DISK_LIMIT and len(files) > 1:
            old = files.pop(0)
            total -= old.stat().st_size
            old.unlink(missing_ok=True)

    def mark_done(self, key: str, tables: Dict[str, str]) -> None:
        """Records that *key* was placed on this game version without a plan to
        keep (it edits the map's BIN, or nothing of it can be placed): it is not
        tried again before the game updates. Builds never read it."""
        if self.folder is None:
            return
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            (self.folder / f"{key}.done").write_text(json.dumps({
                "tables": {self._rel(w): tid for w, tid in tables.items()},
                "game": game_version(self.final_dir)}), encoding="utf-8")
        except OSError as e:
            log.debug(f"[WADALIGN] Could not record a placement: {e}")

    def is_current(self, key: str, table_id: Callable[[str], str]) -> bool:
        """Whether *key* has a plan that still fits the game's files (_fits),
        or was placed on them with nothing to keep (only the files' headers
        are read)."""
        with self._lock:
            plan = self._memory.get(key)
        try:
            if plan is not None:
                return self._fits(plan.tables, [(w, s) for w, s, _c in plan.chunks], plan.meta, table_id) is not None
            if self.folder is None:
                return False
            if not (self.folder / f"{key}.plan").is_file():
                # Nothing kept, so no slot to go by: the WADs it was tried on, as they were
                done = json.loads((self.folder / f"{key}.done").read_text(encoding="utf-8"))
                tables = done["tables"] if isinstance(done.get("tables"), dict) else done
                version = game_version(self.final_dir)
                if isinstance(done.get("game"), str) and done["game"] and version and done["game"] != version:
                    return False
                return all(table_id(self._abs(rel)) == tid for rel, tid in tables.items())
            with open(self.folder / f"{key}.plan", "rb") as f:
                head = f.read(9)
                if head[:5] != _MAGIC:
                    return False
                meta = json.loads(f.read(struct.unpack_from("<I", head, 5)[0]).decode("utf-8"))
            return self._fits({self._abs(rel): tid for rel, tid in meta["tables"].items()},
                              [(self._abs(rel), slot) for rel, slot, _size in meta["chunks"]],
                              dict(meta.get("meta") or {}), table_id) is not None
        except (OSError, ValueError, KeyError, TypeError, AttributeError, struct.error):
            return False

    def _rel(self, wad: str) -> str:
        return os.path.relpath(wad, self.final_dir).replace(os.sep, "/")

    def _abs(self, rel: str) -> str:
        return os.path.abspath(self.final_dir / rel)


# One cache per game folder and plan folder, for the session
_CACHES: Dict[Tuple[str, str], PlanCache] = {}
_CACHES_LOCK = threading.Lock()


def shared_plans(folder: Optional[Path], final_dir: Path) -> PlanCache:
    key = (str(folder), str(final_dir))
    with _CACHES_LOCK:
        if key not in _CACHES:
            _CACHES[key] = PlanCache(folder, final_dir)
        return _CACHES[key]
