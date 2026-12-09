"""Each package's placement, kept: what it writes and the slots it takes.

Placing a big custom skin takes seconds (hundreds of files to host and BINs
to repoint); placing it again gives the same bytes. A plan is that result: the
aligned chunks a package writes, and the borrowed slots and game files it
takes. A build reuses it when none of those were taken by an earlier package
of the same build; a plan is only valid for the game version it was made on
(each WAD's table).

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
RULES = 10


def package_key(path: Path, map_id: Optional[int]) -> Optional[str]:
    """The key of a package's plans: the file (its size and time: the
    injection's link to a stored file shares both, under another name), the
    map and the placement rules."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    text = f"{st.st_size}|{st.st_mtime_ns}|{map_id}|rules{RULES}"
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:24]


def group_key(keys: List[str], map_id: Optional[int]) -> str:
    """The key of the combined placement of several packages, in this order, on this map."""
    text = "group|" + "|".join(keys) + f"|{map_id}|rules{RULES}"
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:24]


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

    # -- reading

    def get(self, key: str, table_id: Callable[[str], str]) -> Optional[Plan]:
        """The plan of *key*, if every WAD it writes still has the table it was planned on."""
        with self._lock:
            plan = self._memory.get(key)
            if plan is not None:
                self._memory.move_to_end(key)
        if plan is None:
            plan = self._load(key)
        if plan is None:
            return None
        try:
            if any(table_id(wad) != tid for wad, tid in plan.tables.items()):
                self.drop(key)
                return None
        except OSError:
            return None
        self._remember(key, plan)
        return plan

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
            (self.folder / f"{key}.done").write_text(
                json.dumps({self._rel(w): tid for w, tid in tables.items()}), encoding="utf-8")
        except OSError as e:
            log.debug(f"[WADALIGN] Could not record a placement: {e}")

    def is_current(self, key: str, table_id: Callable[[str], str]) -> bool:
        """Whether *key* has a plan made on this game version, or was placed on
        it with nothing to keep (only the files' headers are read)."""
        with self._lock:
            plan = self._memory.get(key)
        if plan is not None:
            tables = plan.tables
        elif self.folder is None:
            return False
        elif not (self.folder / f"{key}.plan").is_file():
            try:
                tables = {self._abs(rel): tid for rel, tid in
                          json.loads((self.folder / f"{key}.done").read_text(encoding="utf-8")).items()}
            except (OSError, ValueError, AttributeError):
                return False
        else:
            try:
                with open(self.folder / f"{key}.plan", "rb") as f:
                    head = f.read(9)
                    if head[:5] != _MAGIC:
                        return False
                    meta = json.loads(f.read(struct.unpack_from("<I", head, 5)[0]).decode("utf-8"))
                tables = {self._abs(rel): tid for rel, tid in meta["tables"].items()}
            except (OSError, ValueError, KeyError, struct.error):
                return False
        try:
            return all(table_id(w) == tid for w, tid in tables.items())
        except OSError:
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
