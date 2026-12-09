#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Place a custom mod's files (a map, a font, an announcer...) in the game's WADs.

A skin package is placed by build.PatchBuilder._place (WadAlign's own rules).
Any other mod replaces game files: each file goes where it can, without
changing any archive's table of contents:

1. into its own slot, when it fits there (padded to the slot's size: a BIN
   with dummy objects, a Wwise bank inside its header, any other file with
   zeros after it);
2. a BIN that does not fit stays reachable at its own path: its objects go into
   borrowed slots and its own slot gets a small BIN that links to them;
3. any other file that does not fit (a font, a texture) goes once into a slot
   that holds it: one of the same files' own slots when several carry the same
   bytes, else a borrowed slot. The BINs that name it, the mod's own and the
   game's in the same archives, are then pointed at that path (and placed like
   any BIN). A file nothing names is left out: nothing could load it.

Borrowed slots are Global.wad.client's Teamfight Tactics and Little Legends
assets (host_slots.json, scripts/build_host_slots.py), which no Summoner's Rift,
ARAM or Arena game loads. A mod made for another language's WADs (Map11.ja_JP)
goes into the client's own (Map11.fr_FR): the paths inside are the same.

Not handled yet: uncompressed slots (the game stores voice packs that way),
a Wwise bank that does not fit its own slot, files new to the game, and the
GameData edits of LTK Manager's mod layers.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import struct
import threading
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

import zstandard

from utils.core.logging import get_logger

from .propbin import PropBin
from .wad import decompress, make_frame, path_hash, prefix_budget, read_head_and_toc, wad_toc_data

log = get_logger()

HOST_SLOTS_FILE = Path(__file__).with_name("host_slots.json")
_LOCALE = re.compile(r"^(?P<base>.+)\.(?P<locale>[a-z]{2}_[a-z]{2})\.wad\.client$", re.I)
# BINs bigger than this are not searched for the paths they name
_MAX_SCANNED_BIN = 16 * 1024 * 1024


@dataclass
class ModFile:
    wad: str  # the WAD's name in the package (Bootstrap.windows.wad.client)
    ph: int  # the file's path hash
    data: bytes  # its bytes, decompressed


def read_mod_files(path: Path) -> List[ModFile]:
    """The files of a mod's base layer: the WADs in its WAD/ folder (or at its
    root). Other layers (WAD_<name>/, LTK Manager's optional parts) are left out."""
    files: List[ModFile] = []
    skipped = set()
    with zipfile.ZipFile(path) as zf:
        for zi in zf.infolist():
            name = zi.filename.replace("\\", "/")
            if not name.lower().endswith(".wad.client"):
                continue
            parts = name.split("/")
            if len(parts) > 1 and parts[0].lower() != "wad":
                skipped.add(parts[0])
                continue
            raw = zf.read(zi.filename)
            # A mod often stores the same file under many paths (a font for
            # every language): the same bytes are decompressed once
            seen: Dict[bytes, bytes] = {}
            for ph, e in wad_toc_data(raw).items():
                chunk = raw[e["off"]:e["off"] + e["csz"]]
                key = hashlib.sha1(chunk).digest() if e["type"] == 3 else None
                if key is None:
                    data = chunk
                elif key in seen:
                    data = seen[key]
                else:
                    data = seen[key] = decompress(chunk)
                files.append(ModFile(parts[-1], ph, data))
    if path.name in _noted:  # built ahead several times: said once
        return files
    _noted.add(path.name)
    if skipped:
        log.info(f"[WADALIGN] {path.name}: optional layers not applied: {', '.join(sorted(skipped))}")
    edits = 0
    try:
        layers = (json.loads(zf_meta(path)) or {}).get("Layers") or {}
        edits = sum(len((layer or {}).get("GameData", {}).get("modules", [])) for layer in layers.values())
    except (OSError, ValueError, AttributeError):
        pass
    if edits:
        log.info(f"[WADALIGN] {path.name}: its {edits} GameData edit(s) of the game's BINs are not applied "
                 "(not supported yet)")
    return files


def zf_meta(path: Path) -> bytes:
    """The package's META/info.json (empty when it has none)."""
    with zipfile.ZipFile(path) as zf:
        try:
            return zf.read("META/info.json")
        except KeyError:
            return b"{}"


def prop_strings(raw: bytes) -> Dict[int, str]:
    """{path hash: string} of the path-like strings a PROP BIN holds: each is
    stored after its u16 length, which is how a match is told from bytes that
    only look like text."""
    out: Dict[int, str] = {}
    for m in re.finditer(rb"[A-Za-z0-9_/\.\- ]{4,512}\.[A-Za-z0-9]{2,8}", raw):
        end = m.end()
        for start in range(m.start(), min(m.end() - 4, m.start() + 64)):
            if start >= 2 and struct.unpack_from("<H", raw, start - 2)[0] == end - start:
                s = raw[start:end].decode("latin1")
                out[path_hash(s)] = s
                break
    return out


def pad_payload(data: bytes, usz: int) -> bytes:
    """*data* brought to *usz* bytes, in a way its reader ignores."""
    from .build import pad_bnk_exact, pad_prop_exact

    if len(data) == usz:
        return data
    if data[:4] == b"PROP":
        return pad_prop_exact(data, usz)
    if data[:4] == b"BKHD":
        return pad_bnk_exact(data, usz)
    return data + b"\x00" * (usz - len(data))


# -- the game's archives: where a WAD is, and which BINs name which paths

def _starts_with(chunk: bytes) -> bytes:
    """The first 4 bytes a zstd chunk holds, without decompressing all of it."""
    try:
        with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(chunk)) as reader:
            return reader.read(4)
    except zstandard.ZstdError:
        return b""


# The mods whose left-out parts were logged this session
_noted: Set[str] = set()

_bin_index_cache: Dict[Tuple[str, bytes], Dict[int, List[Tuple[int, str]]]] = {}
_bin_index_lock = threading.Lock()


def bin_index(wad_path: str, toc: dict) -> Dict[int, List[Tuple[int, str]]]:
    """{path hash: [(BIN path hash, the string naming it)]} for the BINs of a
    game WAD, kept while its table is unchanged."""
    head, raw_toc = read_head_and_toc(wad_path)
    key = (os.path.normcase(os.path.abspath(wad_path)), hashlib.sha1(head + raw_toc).digest())
    with _bin_index_lock:
        hit = _bin_index_cache.get(key)
    if hit is not None:
        return hit
    index: Dict[int, List[Tuple[int, str]]] = {}
    with open(wad_path, "rb") as f:
        for bin_ph, e in toc.items():
            if e["type"] != 3 or e["usz"] > _MAX_SCANNED_BIN:
                continue
            f.seek(e["off"])
            chunk = f.read(e["csz"])
            if len(chunk) < 4 or _starts_with(chunk) != b"PROP":
                continue
            try:
                data = decompress(chunk)
            except Exception:  # noqa: BLE001 - not a zstd chunk Rose can read: not a BIN
                continue
            for h, s in prop_strings(data).items():
                index.setdefault(h, []).append((bin_ph, s))
    with _bin_index_lock:
        _bin_index_cache[key] = index
    return index


class HostPool:
    """Global.wad.client's borrowable slots (host_slots.json), checked against
    the game's table: (path, path hash, slot), smallest first."""

    def __init__(self, global_toc: dict, shared_offsets: Set[int]):
        try:
            paths = json.loads(HOST_SLOTS_FILE.read_text(encoding="utf-8"))["slots"]
        except (OSError, ValueError, KeyError) as e:
            log.warning(f"[WADALIGN] No borrowable slots ({e}): files that do not fit are left out")
            paths = []
        self.slots: List[Tuple[str, int, dict]] = []
        for p in paths:
            ph = path_hash(p)
            e = global_toc.get(ph)
            if e and e["type"] == 3 and not e["dup"] and e["off"] not in shared_offsets:
                self.slots.append((p, ph, e))
        self.slots.sort(key=lambda r: (r[2]["usz"], r[2]["csz"]))

    def candidates(self, size: int, frame_len: int, used: Set[int]) -> Iterable[Tuple[str, int, dict]]:
        for p, ph, e in self.slots:
            if ph not in used and e["usz"] >= size and prefix_budget(e["csz"]) >= frame_len + 8:
                yield p, ph, e


class ModPlacer:
    """Places one custom mod for a PatchBuilder: what it would write, and the
    slots it takes (the builder keeps them only when the whole mod is placed)."""

    def __init__(self, builder, used_pool: Set[int], used_slots: Set[Tuple[str, int]], label: str):
        self.b = builder
        self.used_pool = used_pool
        self.used_slots = used_slots
        self.label = label
        self.chunks: List[Tuple[str, dict, bytes]] = []

    # -- helpers

    def _take(self, wad: str, ph: int) -> bool:
        from .build import _wkey

        key = (_wkey(wad), ph)
        if key in self.used_slots:
            return False
        self.used_slots.add(key)
        return True

    def _write(self, wad: str, slot: dict, payload: bytes, key: str) -> None:
        aligned, _lv, _mode = self.b.chunks.aligned(pad_payload(payload, slot["usz"]), slot, key, zero_filler=True)
        self.chunks.append((wad, slot, aligned))

    def _fits(self, slot: dict, data: bytes) -> bool:
        return slot["type"] == 3 and len(data) <= slot["usz"]

    def _host(self, data: bytes, key: str) -> Optional[str]:
        """Write *data* into a borrowed slot; its path, or None when none holds it."""
        frame_len = len(make_frame(data, 3))  # a slot that holds this always takes the file
        for path, ph, slot in self.b.host_pool().candidates(len(data), frame_len, self.used_pool):
            try:
                self._write(self.b.global_wad, slot, data, f"{key}|{ph}")
            except ValueError:
                continue  # its compressed bytes do not fit this one
            self.used_pool.add(ph)
            return path
        return None

    def _place_bin(self, wad: str, ph: int, slot: dict, data: bytes) -> bool:
        """A BIN at its own path: in its slot, or hosted and linked from it."""
        from .build import split_prop

        if not self._take(wad, ph):
            log.warning(f"[WADALIGN] {self.label}: another mod already changes {ph:#018x}")
            return False
        try:
            self._write(wad, slot, data, f"mod|bin|{ph}")
            return True
        except ValueError:
            pass
        for parts in range(1, min(4, PropBin.parse(data).object_count) + 1):
            taken = set(self.used_pool)
            written = len(self.chunks)
            links = []
            for part in split_prop(data, parts):
                host = self._host(part, f"mod|binpart|{ph}")
                if host is None:
                    break
                links.append(host)
            else:
                stub = b"PROP" + struct.pack("<II", 3, len(links))
                for link in links:
                    stub += struct.pack("<H", len(link)) + link.encode("latin1")
                stub += struct.pack("<I", 0)
                try:
                    self._write(wad, slot, stub, f"mod|stub|{ph}")
                    return True
                except ValueError:
                    pass
            self.used_pool.clear()
            self.used_pool.update(taken)
            del self.chunks[written:]
        log.warning(f"[WADALIGN] {self.label}: left out BIN {ph:#018x} ({len(data):,} B): no slot holds it")
        return False

    # -- the mod

    def place(self, files: List[ModFile]) -> None:
        # Where each file goes: (game WAD path, its table, the slot) per file
        targets: Dict[str, Tuple[dict, Set[int]]] = {}
        located: List[Tuple[ModFile, str, dict]] = []
        for f in files:
            wad = self.b.game_wad(f.wad)
            if wad is None:
                log.info(f"[WADALIGN] {self.label}: the game has no {f.wad}: its files are left out")
                continue
            if wad not in targets:
                targets[wad] = self.b._slots(wad)
            toc, shared = targets[wad]
            slot = toc.get(f.ph)
            if slot is None:
                log.debug(f"[WADALIGN] {self.label}: {f.ph:#018x} is new to {f.wad}: left out (not supported yet)")
                continue
            if slot["dup"] or slot["off"] in shared:
                log.debug(f"[WADALIGN] {self.label}: {f.ph:#018x} shares its data with other files: left out")
                continue
            if slot["type"] != 3:
                log.info(f"[WADALIGN] {self.label}: {f.ph:#018x} is stored uncompressed: left out (not supported yet)")
                continue
            located.append((f, wad, slot))
        if not located:
            raise ValueError("none of its files can be placed in this game")

        bins = [(f, wad, slot) for f, wad, slot in located if f.data[:4] == b"PROP"]
        others = [(f, wad, slot) for f, wad, slot in located if f.data[:4] != b"PROP"]

        # The paths every BIN involved names: the mod's own BINs and the game's
        redirects: Dict[int, str] = {}  # path hash -> the path to load instead
        mod_names: Dict[int, str] = {}
        for f, _, _ in bins:
            mod_names.update(prop_strings(f.data))

        def names_of(wad: str, ph: int) -> List[Tuple[str, int, str]]:
            """(WAD, BIN path hash, string) of the game BINs naming *ph*: those of
            *wad*, and of its language's base WAD (Map11 for Map11.fr_FR)."""
            refs = [(wad, b_ph, s) for b_ph, s in bin_index(wad, self.b._slots(wad)[0]).get(ph, [])]
            base = self.b.base_wad(wad)
            if base and base != wad:
                refs += [(base, b_ph, s) for b_ph, s in bin_index(base, self.b._slots(base)[0]).get(ph, [])]
            return refs

        # Other files: same bytes are written once
        groups: Dict[bytes, List[Tuple[ModFile, str, dict]]] = {}
        for item in others:
            groups.setdefault(hashlib.sha256(item[0].data).digest(), []).append(item)
        game_refs: Set[Tuple[str, int]] = set()  # (WAD, BIN path hash) of game BINs naming moved files
        for group in groups.values():
            data = group[0][0].data
            named = []  # (its path, item) for the members something names
            for item in group:
                f, wad, _ = item
                refs = names_of(wad, f.ph)
                name = (refs[0][2] if refs else None) or mod_names.get(f.ph)
                named.append((name, item, refs))
            def in_place(f: ModFile, wad: str, slot: dict) -> bool:
                if self._fits(slot, data) and self._take(wad, f.ph):
                    try:
                        self._write(wad, slot, data, f"mod|file|{f.ph}")
                        return True
                    except ValueError:  # its compressed bytes do not fit
                        self.used_slots.discard((self._wkey(wad), f.ph))
                return False

            # A file nothing names stays at its own path, or is left out: nothing
            # could be pointed elsewhere
            for name, (f, wad, slot), _refs in named:
                if not name and not in_place(f, wad, slot):
                    log.warning(f"[WADALIGN] {self.label}: left out {f.ph:#018x}: it does not fit and nothing names it")
            moved = [row for row in named if row[0]]
            if not moved:
                continue
            # The others: their bytes go once, into the smallest of their own slots
            # that holds them (aligning costs time in proportion to the slot's
            # size), else into a borrowed slot; every other one is then pointed there
            home = None
            for name, (f, wad, slot), _refs in sorted(moved, key=lambda r: (r[1][2]["csz"], len(r[0]))):
                if in_place(f, wad, slot):
                    home = (name, f.ph)
                    break
            if home is None:
                host = self._host(data, "mod|file")
                if host is None:
                    log.warning(f"[WADALIGN] {self.label}: left out {len(moved)} file(s) of {len(data):,} B: no slot holds them")
                    continue
                home = (host, None)
            for name, (f, wad, slot), refs in moved:
                if f.ph != home[1]:
                    redirects[f.ph] = home[0]
                    game_refs.update((ref_wad, bin_ph) for ref_wad, bin_ph, _s in refs)

        # The mod's BINs, pointed at the moved files
        replaced: Set[Tuple[str, int]] = set()
        for f, wad, slot in bins:
            data = self._repointed(f.data, redirects)
            self._place_bin(wad, f.ph, slot, data)
            replaced.add((self._wkey(wad), f.ph))
        # The game's BINs that name a moved file
        if redirects:
            for (wad, bin_ph) in sorted(game_refs, key=lambda k: (k[0], k[1])):
                if (self._wkey(wad), bin_ph) in replaced:
                    continue
                toc, _ = self.b._slots(wad)
                slot = toc[bin_ph]
                with open(wad, "rb") as fh:
                    fh.seek(slot["off"])
                    original = decompress(fh.read(slot["csz"]))
                data = self._repointed(original, redirects)
                if data != original:
                    self._place_bin(wad, bin_ph, slot, data)
                    replaced.add((self._wkey(wad), bin_ph))
        if not self.chunks:
            raise ValueError("none of its files could be placed")
        log.info(f"[WADALIGN] Placed {self.label}: {len(self.chunks)} slot(s), {len(redirects)} file(s) moved")

    @staticmethod
    def _wkey(path: str) -> str:
        from .build import _wkey

        return _wkey(path)

    @staticmethod
    def _repointed(data: bytes, redirects: Dict[int, str]) -> bytes:
        """A BIN with its paths of moved files replaced by where they are now."""
        from .build import replace_prop_string_values

        if not redirects:
            return data
        names = prop_strings(data)
        replacements = {s: redirects[h] for h, s in names.items() if h in redirects}
        return replace_prop_string_values(data, replacements) if replacements else data
