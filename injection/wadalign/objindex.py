"""Which of the game's BINs declares each object: the index GameData edits read
references (and entries modules) through.

One index per WAD, saved on disk under the hash of the WAD's table: a game
patch changes the table, so each index is rebuilt once per patch, in the
background (GameIndex.warm), and every mod shares it. An index is saved only
when every chunk it read was the game's own (none held a patch).
"""
from __future__ import annotations

import hashlib
import json
import os
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable, Dict, Iterator, List, Optional, Tuple

import numpy as np

from utils.core.logging import get_logger

from .bintree import BinObject, decode_object
from .propbin import PropBin
from .wad import cached_toc, decompress, decompress_prefix, holds_patch, read_head_and_toc, read_wad_entry

log = get_logger()

_MAGIC = b"RWOI1"


class Cancelled(Exception):
    pass


def _starts_prop(chunk: bytes) -> bool:
    return decompress_prefix(chunk, 4) == b"PROP"


class WadIndex:
    """The objects of one WAD's BINs: object hash -> the chunks declaring it."""

    def __init__(self, wad: str, toc_id: str, objects: Dict[int, List[int]]):
        self.wad = wad
        self.toc_id = toc_id
        self.objects = objects

    @staticmethod
    def toc_id(wad: str) -> str:
        head, toc = read_head_and_toc(wad)
        digest = hashlib.sha1(head)
        digest.update(toc)
        return digest.hexdigest()[:20]

    @classmethod
    def build(cls, wad: str, toc_id: str,
              cancelled: Callable[[], bool] = lambda: False) -> Tuple["WadIndex", bool]:
        """(the index, whether it read only the game's own bytes). Raises
        Cancelled when *cancelled* says so (asked every 200 chunks)."""
        toc = cached_toc(wad)
        objects: Dict[int, List[int]] = {}
        clean = True
        with open(wad, "rb") as f:
            for n, (ph, e) in enumerate(sorted(toc.items(), key=lambda kv: kv[1]["off"])):
                if n % 200 == 0 and cancelled():
                    raise Cancelled()
                if e["type"] != 3 or e["csz"] < 8:
                    continue
                f.seek(e["off"])
                chunk = f.read(e["csz"])
                if not _starts_prop(chunk):
                    continue
                if holds_patch(chunk):
                    clean = False
                    continue
                try:
                    pb = PropBin.parse(decompress(chunk))
                except ValueError:
                    continue
                for i in range(pb.object_count):
                    objects.setdefault(pb.object_path(i), []).append(ph)
        return cls(wad, toc_id, objects), clean

    def to_bytes(self) -> bytes:
        chunks = sorted({c for cs in self.objects.values() for c in cs})
        at = {c: i for i, c in enumerate(chunks)}
        rows = [(o, at[c]) for o, cs in self.objects.items() for c in cs]  # in file order
        row_bytes = np.array(rows, dtype="<u4").tobytes() if rows else b""
        return (_MAGIC + struct.pack("<II", len(chunks), len(rows))
                + struct.pack(f"<{len(chunks)}Q", *chunks)
                + row_bytes)

    @classmethod
    def from_bytes(cls, wad: str, toc_id: str, data: bytes) -> "WadIndex":
        if data[:5] != _MAGIC:
            raise ValueError("not an object index")
        n_chunks, n_rows = struct.unpack_from("<II", data, 5)
        chunks = struct.unpack_from(f"<{n_chunks}Q", data, 13)
        objects: Dict[int, List[int]] = {}
        for o, c in struct.iter_unpack("<II", data[13 + 8 * n_chunks:13 + 8 * n_chunks + 8 * n_rows]):
            objects.setdefault(o, []).append(chunks[c])
        return cls(wad, toc_id, objects)


class GameIndex:
    """Every WAD's object index, for one game folder (DATA/FINAL)."""

    _lock = threading.Lock()

    def __init__(self, final_dir: Path, cache_dir: Optional[Path]):
        self.final_dir = Path(final_dir)
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self._data_lock = threading.Lock()
        self._wads: Dict[str, WadIndex] = {}
        # Each WAD's table hash by its size and time: a game patch changes them
        # (Rose's own patches keep both, and the table)
        self._stats: Dict[str, list] = {}
        if self.cache_dir is not None:
            try:
                self._stats = json.loads((self.cache_dir / "tables.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._stats = {}

    def toc_id(self, wad: str) -> str:
        st = os.stat(wad)
        rel = os.path.relpath(wad, self.final_dir)
        with self._data_lock:
            known = self._stats.get(rel)
        if known and known[0] == st.st_size and known[1] == st.st_mtime_ns:
            return known[2]
        toc_id = WadIndex.toc_id(wad)
        with self._data_lock:
            self._stats[rel] = [st.st_size, st.st_mtime_ns, toc_id]
        return toc_id

    def _save_stats(self) -> None:
        if self.cache_dir is None:
            return
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_dir / "tables.json.tmp"
            with self._data_lock:
                stats = dict(self._stats)
            tmp.write_text(json.dumps(stats), encoding="utf-8")
            os.replace(tmp, self.cache_dir / "tables.json")
        except OSError as e:
            log.debug(f"[WADALIGN] Could not save the WAD tables' hashes: {e}")

    def wads(self) -> List[str]:
        """Every WAD of the game, in a stable order."""
        out = []
        for root, dirs, files in os.walk(self.final_dir):
            dirs.sort()
            out += [os.path.join(root, f) for f in sorted(files) if f.lower().endswith(".wad.client")]
        return out

    def _cache_file(self, wad: str, toc_id: str) -> Optional[Path]:
        if self.cache_dir is None:
            return None
        rel = os.path.relpath(wad, self.final_dir).replace(os.sep, "_").replace("/", "_")
        return self.cache_dir / f"{rel}.{toc_id}.idx"

    def of(self, wad: str, cancelled: Callable[[], bool] = lambda: False) -> WadIndex:
        """The index of *wad*: in memory, else from disk, else built (and saved)."""
        toc_id = self.toc_id(wad)
        with self._data_lock:
            hit = self._wads.get(wad)
        if hit is not None and hit.toc_id == toc_id:
            return hit
        cache = self._cache_file(wad, toc_id)
        index = None
        if cache is not None and cache.is_file():
            try:
                index = WadIndex.from_bytes(wad, toc_id, cache.read_bytes())
            except (OSError, ValueError, struct.error):
                index = None
        if index is None:
            index, clean = WadIndex.build(wad, toc_id, cancelled)
            if clean and cache is not None:
                try:
                    cache.parent.mkdir(parents=True, exist_ok=True)
                    with self._data_lock:
                        for old in cache.parent.glob(cache.name.rsplit(".", 2)[0] + ".*.idx"):
                            if old != cache:
                                old.unlink(missing_ok=True)  # an earlier patch's
                        tmp = cache.with_suffix(".tmp")
                        tmp.write_bytes(index.to_bytes())
                        os.replace(tmp, cache)
                except OSError as e:
                    log.debug(f"[WADALIGN] Could not save the object index of {os.path.basename(wad)}: {e}")
        with self._data_lock:
            self._wads[wad] = index
        return index

    def declaring(self, object_hash: int, first: Optional[List[str]] = None) -> Iterator[Tuple[str, int]]:
        """(WAD, chunk) of every BIN declaring the object: the WADs in *first*, then the rest."""
        order = list(first or []) + [w for w in self.wads() if w not in (first or [])]
        for wad in order:
            for chunk in self.of(wad).objects.get(object_hash, ()):
                yield wad, chunk

    def warm(self, cancelled: Callable[[], bool] = lambda: False,
             progress: Optional[Callable[[int, int], None]] = None) -> bool:
        """Index every WAD not indexed for its current table (after a game
        patch). Stops as soon as *cancelled* says so; True when all are.
        *progress* is told (WADs done, WADs to do) as it goes."""
        if not self._lock.acquire(blocking=False):
            return False
        t0, built = time.perf_counter(), 0
        try:
            wads = self.wads()
            missing = []
            for wad in wads:
                cache = self._cache_file(wad, self.toc_id(wad))
                if cache is None or not cache.is_file():
                    missing.append(wad)
            if not missing:
                log.info(f"[WADALIGN] Object index ready ({len(wads)} game WADs, this game version)")
                return True
            log.info(f"[WADALIGN] Object index: indexing {len(missing)} of {len(wads)} game WAD(s) "
                     "in the background (once per game version)")
            if cancelled():
                raise Cancelled()
            if progress is not None:
                progress(0, len(missing))
            if len(missing) == 1:
                self.of(missing[0], cancelled)
                built = 1
            else:
                workers = min(4, max(1, (os.cpu_count() or 2) - 1))
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [pool.submit(self.of, wad, cancelled) for wad in missing]
                    try:
                        for future in as_completed(futures):
                            future.result()
                            if cancelled():
                                raise Cancelled()
                            built += 1
                            if progress is not None and built < len(missing):
                                progress(built, len(missing))
                    finally:
                        for future in futures:
                            future.cancel()
            log.info(f"[WADALIGN] Object index ready: {built} WAD(s) indexed in {time.perf_counter() - t0:.0f}s")
            return True
        except Cancelled:
            log.info(f"[WADALIGN] Object index paused ({built} of {len(missing)} WAD(s) done): "
                     "it goes on at the next lobby or start")
            return False
        finally:
            self._save_stats()
            self._lock.release()


def find_files(wads: List[str], hashes: set) -> Dict[int, str]:
    """{path hash: the first of *wads* holding it} for each of *hashes* one of
    them holds: only their tables are read."""
    from .wad import ENTRY_SIZE

    found: Dict[int, str] = {}
    left = set(hashes)
    for wad in wads:
        if not left:
            break
        try:
            _head, toc = read_head_and_toc(wad)
        except (OSError, ValueError):
            continue
        phs = np.frombuffer(toc, dtype="<u8").reshape(-1, ENTRY_SIZE // 8)[:, 0]
        wanted = np.fromiter(left, dtype=np.uint64, count=len(left))
        for h in phs[np.isin(phs, wanted)]:
            found[int(h)] = wad
            left.discard(int(h))
    return found


def read_file(wad: str, ph: int, final_dir: Optional[str] = None) -> Optional[bytes]:
    """A game file's bytes (decompressed), or None when it holds a patch."""
    e = cached_toc(wad).get(ph)
    if e is None:
        return None
    with open(wad, "rb") as f:
        f.seek(e["off"])
        raw = f.read(e["csz"])
    if e["type"] in (3, 4):  # 4: several zstd frames
        if raw.startswith(b"\x28\xb5\x2f\xfd") and holds_patch(raw):
            return None
        return read_wad_entry(wad, e, raw, final_dir)
    return raw if e["type"] == 0 else None


class GameReader:
    """The game's own copy of objects, by hash, for GameData references."""

    def __init__(self, index: GameIndex):
        self.index = index
        self._bins: Dict[Tuple[str, int], Optional[PropBin]] = {}
        self._toc: Dict[str, dict] = {}

    def _bin(self, wad: str, chunk: int) -> Optional[PropBin]:
        key = (wad, chunk)
        if key not in self._bins:
            if wad not in self._toc:
                self._toc[wad] = cached_toc(wad)
            e = self._toc[wad].get(chunk)
            pb = None
            if e is not None:
                with open(wad, "rb") as f:
                    f.seek(e["off"])
                    raw = f.read(e["csz"])
                if not holds_patch(raw):
                    pb = PropBin.parse(read_wad_entry(wad, e, raw, str(self.index.final_dir)))
            self._bins[key] = pb
        return self._bins[key]

    def read_bin(self, wad: str, chunk: int) -> Optional[bytes]:
        pb = self._bin(wad, chunk)
        return pb.to_bytes() if pb is not None else None

    def entry(self, object_hash: int, first: Optional[List[str]] = None) -> Optional[BinObject]:
        """The game's first copy of the object (the WADs in *first* searched first)."""
        for wad, chunk in self.index.declaring(object_hash, first):
            pb = self._bin(wad, chunk)
            if pb is None:
                continue
            for i in range(pb.object_count):
                if pb.object_path(i) == object_hash:
                    return decode_object(pb.classes[i], pb.objects[i])
        return None
