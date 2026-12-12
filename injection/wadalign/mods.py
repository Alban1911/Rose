#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Place a custom mod's files (a map, a font, an announcer...) in the game's WADs.

A skin package is placed by build.PatchBuilder._place (WadAlign's own rules).
Any other mod replaces game files: each file goes where it can, without
changing any archive's table of contents:

1. into its own slot, when it fits there (padded to the slot's size: a BIN
   with dummy objects, a Wwise bank inside its header, any other file with
   zeros after it);
2. a BIN that does not fit stays reachable at its own path: some of its
   objects go into borrowed slots, and its own slot keeps the others and links
   to those (ModPlacer.place_hosted: a map's BIN keeps its map skins and game
   modes, which the game reads before following links). Not the interface's
   (UI.wad.client): one of its BINs fits its slot or is left out;
3. any other file that does not fit (a font, a texture) goes once into a slot
   that holds it: one of the same files' own slots when several carry the same
   bytes, else a borrowed slot. The BINs that name it, the mod's own and the
   game's in the same archives, are then pointed at that path (and placed like
   any BIN). A file nothing names is left out: nothing could load it.

Before that, what needs no slot is taken out, and what a custom skin no longer
uses is given to it:

- a file for the WADs of another map than the game's is not placed: that map
  is not loaded, and its files would take the slots this map's need;
- a file the same as the game's own at its path is not written; one at a new
  path that is a copy of a game file (mods move the game's files they use
  under their own folder) is not placed: what names it is pointed at the
  game's copy;
- a TEX is written as a DDS: a padded TEX is misread by the game;
- a Wwise bank only goes in a slot of its kind (the game loads a bank by its
  file's name: an audio bank in a font's slot played no sound): its own, the
  one of the same name its skin frees, another skin's of its champion, or one
  the map lends, renamed as Wwise would have built it there. An uncompressed
  slot, as audio banks' are, takes it with its header padded. A bank holding
  nothing but its header is the game's own of the same ID;
- the files the game's versions of the skin BINs it replaces name, and its own
  versions do not (the base mesh, textures and voice pack), free their slots
  for its files. An uncompressed one takes a file whose reader ignores what
  follows it (a mesh, a voice pack): the file, zeros, then 32 bytes that keep
  the slot's checksum.

Every layer of the mod applies (WAD/, then each WAD_<layer>/ by priority),
and so do its GameData edits of the game's BINs (gamedata.py): an edited BIN is
placed like the mod's own; the map's main BIN is the builder's, which skins edit
too, and is placed when the patch is made.

Borrowed slots are Global.wad.client's Teamfight Tactics and Little Legends
assets (host_slots.json, scripts/build_host_slots.py), which no Summoner's Rift,
ARAM or Arena game loads, the fonts of the languages the client is not in
(font_hosts: several MB each, for a mesh or a voice pack), and the slots a
custom skin frees. A mod made for
another language's WADs (Map11.ja_JP) goes into the client's own (Map11.fr_FR):
the paths inside are the same.

A file at its own path whose slot is uncompressed (a voice pack, an audio
bank) is written as it is, with room after it or its header padded.

GameData .ptch override files are not yet applied during placement.
"""

from __future__ import annotations

import bisect
import collections
import functools
import hashlib
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import struct
import threading
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

import numpy as np
import xxhash
import zstandard

from utils.core.logging import get_logger

from .bintree import (
    CONTAINERS, FILE, MAP, OPTION, STRING, STRUCTS, Value, decode_object, encode_object, fnv1a, rewrite_paths,
)
from .propbin import PropBin
from .textures import TEX_BGRA8, TEX_DXT5, TEX_HEADER, bgra_tex_as_dxt5, tex_info
from .wad import (
    HEADER_SIZE, decompress, decompress_prefix, decompress_subchunks, find_subchunk_toc_in_wad,
    holds_patch, make_frame, path_hash, prefix_budget, read_head_and_toc, read_wad_entry,
    read_wad_entry_prefix, subchunk_meta, wad_toc_data,
)

log = get_logger()

HOST_SLOTS_FILE = Path(__file__).with_name("host_slots.json")
_LOCALE = re.compile(r"^(?P<base>.+)\.(?P<locale>[a-z]{2}_[a-z]{2})\.wad\.client$", re.I)
# A map's own WADs (Map11.wad.client, Map11.fr_FR.wad.client): loaded on that map only
_MAP_WAD = re.compile(r"^map(?P<map>\d+)\.", re.I)
# BINs bigger than this are not searched for the paths they name
_MAX_SCANNED_BIN = 16 * 1024 * 1024

# A file this big only tries the fast compression levels for its own slot
_FAST_ONLY_ABOVE = 256 * 1024
# Threads making hosted files' bytes (zstd and numpy work outside the GIL)
_WORKERS = max(2, min(8, (os.cpu_count() or 2) - 1))

# A path-like string in a BIN (prop_strings reads them the same way)
_PATHLIKE = re.compile(rb"[A-Za-z0-9_/\.\- ]{4,512}\.[A-Za-z0-9]{2,8}")
_PATHLIKE_WHOLE = re.compile(rb"[A-Za-z0-9_/\.\- ]{1,512}\.[A-Za-z0-9]{2,8}")


def _target_hash(path: str) -> int:
    """The path hash a redirect points at: a path's, or the hash a name known by
    hash only spells ("#<16 hex digits>.<ext>")."""
    if path.startswith("#"):
        return int(path[1:17], 16)
    return path_hash(path)


def _repoint_value(v: Value, strings: Dict[str, str], files: Dict[int, int]) -> bool:
    """Repoints the strings and file hashes in a decoded value; whether any changed."""
    if v.kind == STRING:
        new = strings.get(v.data.decode("latin1").lower())
        if new:
            v.data = new.encode("latin1")
            return True
        return False
    if v.kind == FILE:
        new = files.get(struct.unpack("<Q", v.data)[0])
        if new is not None:
            v.data = struct.pack("<Q", new)
            return True
        return False
    hit = False
    if v.kind in CONTAINERS or v.kind == OPTION:
        for item in v.data[1]:
            hit |= _repoint_value(item, strings, files)
    elif v.kind == MAP:
        for k, item in v.data[2]:
            hit |= _repoint_value(k, strings, files) | _repoint_value(item, strings, files)
    elif v.kind in STRUCTS and v.data is not None:
        for f in v.data.fields:
            hit |= _repoint_value(f.value, strings, files)
    return hit


# A file's usual extension by its first bytes (for one a BIN names by hash only)
_EXT_OF_MAGIC = {b"TEX\x00": "tex", b"DDS ": "dds", b"r3d2": "anm", b"PROP": "bin", b"BKHD": "bnk",
                 b"r3d3": "anm", b"[Obj": "sco"}

VFX_CLASS = fnv1a("VfxSystemDefinitionData")
# What a map's BIN keeps in its own slot whatever is hosted: the game reads it
# before following the BIN's links (it crashes entering the game otherwise)
_KEEP_IN_PLACE = {fnv1a("MapSkin"), fnv1a("GameModeMapData")}
# Each map's main BIN (data/maps/shipping/mapN/mapN.bin): never hosted whole
MAP_BINS = {path_hash(f"data/maps/shipping/map{n}/map{n}.bin") for n in range(100)}


def links_borrowed_files(wad: str) -> bool:
    """Whether a BIN of *wad* may link parts of itself put in borrowed slots:
    any but the interface's (UI.wad.client, UI.fr_FR.wad.client). A cursor's or
    health bars' BIN linking its parts there crashed the game as its loading
    screen opened; a champion's, a map's or the fonts' (Bootstrap) BIN linking
    them loads."""
    return not os.path.basename(wad).lower().startswith("ui.")


@dataclass
class ModFile:
    wad: str  # the WAD's name in the package (Bootstrap.windows.wad.client)
    ph: int  # the file's path hash
    data: bytes  # its bytes, decompressed


def _layer_order(path: Path) -> Dict[str, int]:
    """Each layer's rank in the order layers apply: the base layer first, then
    by priority, then by name (META/info.json)."""
    try:
        layers = (json.loads(zf_meta(path).decode("utf-8-sig")) or {}).get("Layers") or {}
    except (OSError, ValueError, AttributeError):
        layers = {}
    ordered = sorted(layers.items(), key=lambda kv: (
        0 if kv[0].lower() == "base" else 1, (kv[1] or {}).get("Priority", 0), kv[0]))
    return {name.lower(): rank for rank, (name, _meta) in enumerate(ordered)}


def is_modpkg(path: Path) -> bool:
    from utils.core.modpkg import is_modpkg as check
    return check(path)


def _read_modpkg_files(path: Path) -> List[ModFile]:
    """Every layer's game files of a .modpkg, the base layer first then by
    priority (then name); a later layer's file replaces an earlier one's."""
    from utils.core.modpkg import ModPackage

    files: Dict[Tuple[str, int], ModFile] = {}
    with ModPackage.open(path) as pkg:
        rows = sorted(pkg.layer_files(), key=lambda r: (0 if r[0].lower() == "base" else 1, r[1], r[0]))
        layers = sorted({r[0] for r in rows})
        for _layer, _priority, wad, ph, record in rows:
            files[(wad.lower(), ph)] = ModFile(wad, ph, pkg.read(record))
    if len(layers) > 1 and path.name not in _noted:
        log.info(f"[WADALIGN] {path.name}: layers {', '.join(layers)}")
    _noted.add(path.name)
    return list(files.values())


_HASH_NAME = re.compile(r"^[0-9a-f]{16}$", re.I)


def _folder_file_hash(inner: str) -> int:
    """The path hash of a file of an unpacked WAD folder: its game path, or
    the hash itself when the file is named by it (0123456789abcdef.dds)."""
    stem = inner.rsplit(".", 1)[0] if "." in inner.rsplit("/", 1)[-1] else inner
    if "/" not in inner and _HASH_NAME.match(stem):
        return int(stem, 16)
    return path_hash(inner)


def read_mod_files(path: Path, check=lambda: None) -> List[ModFile]:
    """The files of every layer of a mod: its base layer (the WADs in WAD/, or
    at its root), then each other layer's (WAD_<layer>/) in layer order; a
    later layer's file replaces an earlier one's at the same path. A WAD is an
    archive (Name.wad.client) or an unpacked folder of that name, whose files
    are named by their game path or by its hash. A .modpkg's layers the same way.
    *check* is called as the files are read (a build's: it raises when the
    build is called off)."""
    if is_modpkg(path):
        return _read_modpkg_files(path)
    rank = _layer_order(path)
    # Per layer: (WAD name, the archive's bytes) and {WAD name: {path hash: bytes}} for folders
    archives: Dict[str, List[Tuple[str, bytes]]] = {}
    folders: Dict[str, Dict[str, Dict[int, bytes]]] = {}
    with zipfile.ZipFile(path) as zf:
        for zi in zf.infolist():
            check()
            name = zi.filename.replace("\\", "/")
            if name.endswith("/"):
                continue
            parts = name.split("/")
            at = next((i for i, part in enumerate(parts) if part.lower().endswith(".wad.client")), None)
            if at is None or at > 1:
                continue
            folder = parts[0].lower() if at == 1 else "wad"
            if folder == "wad":
                layer = "base"
            elif folder.startswith("wad_"):
                layer = folder[4:]
            else:
                continue  # not a layer's folder
            if at == len(parts) - 1:
                archives.setdefault(layer, []).append((parts[at], zf.read(zi.filename)))
            else:
                inner = "/".join(parts[at + 1:])
                folders.setdefault(layer, {}).setdefault(parts[at], {})[_folder_file_hash(inner)] = zf.read(zi.filename)
    files: Dict[Tuple[str, int], ModFile] = {}
    layers = set(archives) | set(folders)
    for layer in sorted(layers, key=lambda n: (rank.get(n, 0 if n == "base" else len(rank) + 1), n)):
        for wad_name, raw in archives.get(layer, []):
            # A mod often stores the same file under many paths (a font for
            # every language): the same bytes are decompressed once
            toc = wad_toc_data(raw)
            table = find_subchunk_toc_in_wad(wad_name, raw, toc)
            head = raw[:HEADER_SIZE]
            raw_toc = memoryview(raw)[HEADER_SIZE:]
            seen = {}
            for ph, e in toc.items():
                chunk = raw[e["off"]:e["off"] + e["csz"]]
                # Type 3: one zstd frame; type 4: several (a big file in sub-chunks)
                data = chunk
                if e["type"] in (3, 4):
                    meta = subchunk_meta(head, raw_toc, e["idx"]) if e["type"] == 4 and table is not None else None
                    key = (hashlib.sha1(chunk).digest(), meta)
                    if key not in seen:
                        check()
                        seen[key] = decompress(chunk) if meta is None else decompress_subchunks(chunk, *meta, table)
                    data = seen[key]
                files[(wad_name.lower(), ph)] = ModFile(wad_name, ph, data)
        for wad_name, entries in folders.get(layer, {}).items():
            for ph, data in entries.items():
                files[(wad_name.lower(), ph)] = ModFile(wad_name, ph, data)
    if len(layers) > 1 and path.name not in _noted:
        log.info(f"[WADALIGN] {path.name}: layers {', '.join(sorted(layers))}")
    _noted.add(path.name)
    return list(files.values())


@functools.lru_cache(maxsize=512)
def _package_wads(path: str, size: int, mtime_ns: int) -> frozenset:
    names = set()
    if is_modpkg(Path(path)):
        from utils.core.modpkg import ModPackage

        with ModPackage.open(path) as pkg:
            names = {row[2].lower() for row in pkg.layer_files()}
    else:
        with zipfile.ZipFile(path) as zf:
            for name in zf.namelist():
                parts = name.replace("\\", "/").split("/")
                at = next((i for i, part in enumerate(parts) if part.lower().endswith(".wad.client")), None)
                if at is not None and at <= 1:
                    names.add(parts[at].lower())
    return frozenset(names)


def package_wads(path: Path) -> frozenset:
    """The names (lowercase) of the WADs a package has files for, read from its
    table of contents only; empty for one that cannot be read."""
    try:
        st = os.stat(path)
        return _package_wads(str(path), st.st_size, st.st_mtime_ns)
    except (OSError, ValueError, zipfile.BadZipFile):
        return frozenset()


def has_interface_wads(path: Path) -> bool:
    """Whether a package has files for the interface's WADs, whose BINs
    links_borrowed_files refuses."""
    return any(name.startswith("ui.") for name in package_wads(path))


def package_maps(path: Path) -> List[int]:
    """The maps a package has files for (its Map11.wad.client, Map11.fr_FR...),
    from its table of contents: a map mod made for Summoner's Rift says [11]."""
    maps = {int(m.group("map")) for m in map(_MAP_WAD.match, package_wads(path)) if m}
    return sorted(maps)


def zf_meta(path: Path) -> bytes:
    """The package's META/info.json (empty when it has none)."""
    with zipfile.ZipFile(path) as zf:
        try:
            return zf.read("META/info.json")
        except KeyError:
            return b"{}"


_PATH_STRINGS: "collections.OrderedDict[bytes, Tuple[Tuple[int, str], ...]]" = collections.OrderedDict()
_PATH_STRINGS_LOCK = threading.Lock()


def path_strings(raw: bytes, check=lambda: None) -> Tuple[Tuple[int, str], ...]:
    """(offset, text) of each path-like string a PROP BIN holds: each is stored
    after its u16 length, which is how a match is told from bytes that only
    look like text. Kept: the same BIN is read several times while placing a
    mod. *check* is called as a big BIN is read (a build's: it raises when the
    build is called off; a BIN of several MB takes tenths of a second)."""
    with _PATH_STRINGS_LOCK:
        hit = _PATH_STRINGS.get(raw)
        if hit is not None:
            _PATH_STRINGS.move_to_end(raw)
            return hit
    out = []
    for n_match, m in enumerate(_PATHLIKE.finditer(raw)):
        if n_match % 32 == 31:
            check()
        # The stored length says where the string ends: the bytes after it (a
        # field's name hash) can look like more of the path to the pattern
        for start in range(m.start(), min(m.end() - 4, m.start() + 64)):
            if start < 2:
                continue
            n = struct.unpack_from("<H", raw, start - 2)[0]
            if 4 <= n and start + n <= m.end() and _PATHLIKE_WHOLE.fullmatch(raw, start, start + n):
                out.append((start, raw[start:start + n].decode("latin1")))
                break
    found = tuple(out)
    with _PATH_STRINGS_LOCK:
        _PATH_STRINGS[raw] = found
        while len(_PATH_STRINGS) > 1024:
            _PATH_STRINGS.popitem(last=False)
    return found


# Fixed-size value kinds a map's keys or values can be (bintree's, without hashes: their width varies)
_FIXED_SIZE = {1: 1, 2: 1, 3: 1, 4: 2, 5: 2, 6: 4, 7: 4, 8: 8, 9: 8, 10: 4, 11: 8, 12: 12, 13: 16,
               14: 64, 15: 4, 18: 8, 132: 4, 135: 1}


def wanted_hashes(hashes) -> np.ndarray:
    """*hashes* as hash_offsets looks them up: sorted, once for the many BINs
    they are looked for in (the game's paths are hundreds of thousands)."""
    wanted = np.fromiter(hashes, dtype=np.uint64, count=len(hashes))
    wanted.sort()
    return wanted


def hash_offsets(raw: bytes, hashes) -> List[Tuple[int, int]]:
    """(offset, hash) of every file value of *raw* (a BIN) that is one of
    *hashes* (a set, or wanted_hashes of one): a file value follows its type
    byte (0x12), alone or as the items of a list of files."""
    wanted = hashes if isinstance(hashes, np.ndarray) else wanted_hashes(hashes)
    if len(wanted) == 0 or len(raw) < 9:
        return []
    arr = np.frombuffer(raw, dtype=np.uint8)
    marks = np.nonzero(arr[:-8] == 0x12)[0]
    starts = [marks + 1]
    # Lists of files: 0x80/0x81, item type 0x12, size, count, then the items
    for m in marks[(marks > 0) & ((arr[np.maximum(marks - 1, 0)] & 0xFE) == 0x80)]:
        m = int(m)
        if m + 9 <= len(raw):
            count = struct.unpack_from("<I", raw, m + 5)[0]
            if 0 < count and m + 9 + 8 * count <= len(raw):
                starts.append(m + 9 + 8 * np.arange(count))
    # Options of a file: 0x85, item type 0x12, count 1, the value
    opt = marks[(marks > 0) & (arr[np.maximum(marks - 1, 0)] == 0x85) & (arr[marks + 1] == 1)]
    starts.append(opt + 2)
    # Maps with files as keys or values: 0x86, key type, value type, size, count, pairs
    for m in np.nonzero(arr[:-12] == 0x86)[0]:
        m = int(m)
        kk, vk = raw[m + 1], raw[m + 2]
        if 0x12 not in (kk, vk):
            continue
        ks, vs = _FIXED_SIZE.get(kk), _FIXED_SIZE.get(vk)
        if ks is None or vs is None or m + 11 > len(raw):
            continue
        size, count = struct.unpack_from("<II", raw, m + 3)
        if count == 0 or size != 4 + count * (ks + vs) or m + 11 + count * (ks + vs) > len(raw):
            continue
        first = m + 11 + (0 if kk == 0x12 else ks)
        starts.append(first + (ks + vs) * np.arange(count))
        if kk == 0x12 and vk == 0x12:
            starts.append(first + 8 + (ks + vs) * np.arange(count))
    pos = np.unique(np.concatenate(starts))
    pos = pos[pos + 8 <= len(raw)]
    values = np.zeros(len(pos), dtype=np.uint64)
    for k in range(8):
        values |= arr[pos + k].astype(np.uint64) << np.uint64(8 * k)
    at = np.searchsorted(wanted, values)
    at[at == len(wanted)] = 0
    hit = np.nonzero(wanted[at] == values)[0]
    return [(int(pos[i]), int(values[i])) for i in hit]


def prop_strings(raw: bytes, check=lambda: None) -> Dict[int, str]:
    """{path hash: string} of the path-like strings a PROP BIN holds."""
    return {path_hash(s): s for _start, s in path_strings(raw, check)}


def tex_as_dds(tex: bytes) -> Optional[bytes]:
    """A TEX texture (DXT1, DXT5 or BGRA8, with or without mipmaps) as the same
    image in a DDS file; None for one this does not convert.

    The game misreads a TEX with bytes after it (a padded loading screen showed
    half blank), and every texture that does not fill its slot exactly is
    padded. A DDS's header says where each mipmap is, and the game loads a DDS
    wherever it expects a TEX."""
    if len(tex) < 12 or tex[:4] != b"TEX\x00":
        return None
    w, h, _ext, fmt, _res, flags = struct.unpack_from("<HHBBBB", tex, 4)
    if not w or not h or flags & ~1:
        return None
    if fmt in (10, 12):  # DXT1, DXT5: 4x4 blocks
        four, block = (b"DXT1", 8) if fmt == 10 else (b"DXT5", 16)

        def level(mw: int, mh: int) -> int:
            return max(1, (mw + 3) // 4) * max(1, (mh + 3) // 4) * block
    elif fmt == 20:  # BGRA8
        four = None

        def level(mw: int, mh: int) -> int:
            return mw * mh * 4
    else:
        return None
    sizes, mw, mh = [], w, h
    while True:
        sizes.append(level(mw, mh))
        if not flags & 1 or (mw == 1 and mh == 1):
            break
        mw, mh = max(1, mw // 2), max(1, mh // 2)
    body = tex[12:]
    if sum(sizes) > len(body):
        return None
    # A TEX holds its mipmaps smallest first, a DDS biggest first
    mips, pos = [], 0
    for n in reversed(sizes):
        mips.append(body[pos:pos + n])
        pos += n
    mips.reverse()
    count = len(mips)
    dds_flags = 0x1 | 0x2 | 0x4 | 0x1000 | (0x20000 if count > 1 else 0) | (0x80000 if four else 0x8)
    caps = 0x1000 | (0x400008 if count > 1 else 0)
    if four:
        pixel_format = struct.pack("<II4s5I", 32, 0x4, four, 0, 0, 0, 0, 0)
    else:
        pixel_format = struct.pack("<II4s5I", 32, 0x41, b"\0\0\0\0", 32, 0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000)
    header = (struct.pack("<4s7I44s", b"DDS ", 124, dds_flags, h, w, len(mips[0]), 0, count, b"\0" * 44)
              + pixel_format + struct.pack("<5I", caps, 0, 0, 0, 0))
    return header + b"".join(mips)


# DDS pixel formats by four-character code: bytes per 4x4 block
_DDS_BLOCKS = {b"DXT1": 8, b"DXT3": 16, b"DXT5": 16, b"ATI1": 8, b"BC4U": 8, b"ATI2": 16, b"BC5U": 16}


def _dds_level_size(fourcc: bytes, bits: int, w: int, h: int) -> int:
    block = _DDS_BLOCKS.get(fourcc)
    if block:
        return max(1, (w + 3) // 4) * max(1, (h + 3) // 4) * block
    return w * h * bits // 8


def smaller_textures(data: bytes):
    """The same texture without its largest sizes, smaller each time: a DDS
    (a TEX made one, tex_as_dds) whose mipmaps start at the next size down.
    Nothing for a file that is not a texture, has one size only, or a DDS
    format this does not read (DX10)."""
    dds = tex_as_dds(data) if data[:4] == b"TEX\x00" else data
    if not dds or dds[:4] != b"DDS " or len(dds) < 128:
        return
    h, w = struct.unpack_from("<II", dds, 12)
    mips = struct.unpack_from("<I", dds, 28)[0]
    fourcc = dds[84:88]
    pf_flags, bits = struct.unpack_from("<I", dds, 80)[0], struct.unpack_from("<I", dds, 88)[0]
    if fourcc == b"DX10" or (pf_flags & 0x4 and fourcc not in _DDS_BLOCKS) or (not pf_flags & 0x4 and not bits):
        return
    header, body = bytearray(dds[:128]), dds[128:]
    while mips > 1 and w > 1 and h > 1:
        top = _dds_level_size(fourcc if pf_flags & 0x4 else b"", bits, w, h)
        if top > len(body):
            return
        body = body[top:]
        w, h, mips = max(1, w // 2), max(1, h // 2), mips - 1
        struct.pack_into("<II", header, 12, h, w)
        # The top level's size (compressed) or a row's (uncompressed)
        struct.pack_into("<I", header, 20, _dds_level_size(fourcc, bits, w, h) if pf_flags & 0x4 else w * bits // 8)
        struct.pack_into("<I", header, 28, mips)
        if mips == 1:
            struct.pack_into("<I", header, 8, struct.unpack_from("<I", header, 8)[0] & ~0x20000)
        yield bytes(header) + body, w, h


# Files whose reader may read what follows them (or whose padding is their
# own): never written into an uncompressed slot, where the bytes after the
# file are zeros and then 32 bytes that keep the slot's checksum
_RAW_UNSAFE = (b"PROP", b"PTCH", b"BKHD", b"TEX\x00", b"DDS ")
# Room an uncompressed slot keeps after the file for those bytes
RAW_ROOM = 2048


def raw_slot_takes(data: bytes, usz: int) -> bool:
    """Whether an uncompressed (type 0) slot of *usz* bytes can take *data*:
    a mesh, a skeleton, an animation or a voice pack, with room after it."""
    return data[:4] not in _RAW_UNSAFE and len(data) + RAW_ROOM <= usz


def _same_empty_bank(mine: bytes, game: bytes) -> bool:
    """Whether both are the same Wwise bank holding nothing: only its header
    (BKHD), with the same version and ID. They differ by the language and the
    build they were made for; the game's own stands for the mod's, which could
    not be written anyway (its slot is these few bytes, uncompressed)."""
    if mine[:4] != b"BKHD" or game[:4] != b"BKHD" or len(mine) != len(game) or not 16 <= len(mine) <= 64:
        return False
    return struct.unpack_from("<I", mine, 4)[0] == len(mine) - 8 and mine[4:16] == game[4:16]


_BANK_KINDS = ("_events.bnk", "_audio.bnk")


def _bank_kind(name: str) -> str:
    """What a slot's name must end with to take the bank *name*: the game
    loads a bank by its file's name (an events bank in an _audio.bnk slot
    loaded no event), so one never goes in a slot of another kind."""
    low = name.lower()
    return next((kind for kind in _BANK_KINDS if low.endswith(kind)), ".bnk")


def _fills_its_slot(f: "ModFile", slot: dict) -> bool:
    """Whether a TEX is exactly the size of its own (zstd) slot: written there
    as it is, nothing follows it."""
    return f.data[:4] == b"TEX\x00" and slot["type"] == 3 and len(f.data) == slot["usz"]


def _as_dds(f: "ModFile") -> "ModFile":
    """*f* with a TEX's bytes as a DDS (tex_as_dds), when it converts."""
    if f.data[:4] == b"TEX\x00":
        dds = tex_as_dds(f.data)
        if dds is not None:
            return ModFile(f.wad, f.ph, dds)
    return f


def _reach(roots: List[int], read, known: Set[int], follow: Dict[int, int],
           check=lambda: None) -> Tuple[Set[int], Dict[int, str]]:
    """The path hashes a BIN graph reaches from *roots*: links, path strings
    and file hashes (those in *known*), each through *follow* first; with the
    names the strings give. *read*(path hash) is a BIN's bytes or None."""
    seen: Set[int] = set()
    names: Dict[int, str] = {}
    todo = list(roots)
    wanted = wanted_hashes(known)
    while todo:
        ph = todo.pop()
        ph = follow.get(ph, ph)
        if ph in seen:
            continue
        seen.add(ph)
        data = read(ph)
        if data is None:
            continue
        check()
        try:
            links = PropBin.parse(data).dependencies
        except Exception:  # noqa: BLE001 - a BIN Rose cannot read names nothing
            links = []
        for text in [d.decode("latin1") for d in links] + [t for _at, t in path_strings(data, check)]:
            h = path_hash(text)
            names.setdefault(h, text)
            todo.append(h)
        todo.extend(h for _at, h in hash_offsets(data, wanted))
    return seen, names


def pad_payload(data: bytes, usz: int, dummy_index: int = 100) -> bytes:
    """*data* brought to *usz* bytes, in a way its reader ignores. A BIN's
    padding objects start at *dummy_index* (BINs loaded together take
    different ranges)."""
    from .build import pad_bnk_exact, pad_prop_exact

    if len(data) == usz:
        return data
    if data[:4] == b"PROP":
        return pad_prop_exact(data, usz, dummy_index)
    if data[:4] == b"BKHD":
        return pad_bnk_exact(data, usz)
    return data + b"\x00" * (usz - len(data))


# -- the game's archives: where a WAD is, and which BINs name which paths

def _starts_with(chunk: bytes, n: int = 4) -> bytes:
    """The first *n* bytes a zstd chunk holds, without decompressing all of it."""
    return decompress_prefix(chunk, n)


# The mods whose left-out parts were logged this session
_noted: Set[str] = set()

# BINs already repointed (ModPlacer._repointed), by the BIN's bytes and the
# moves it names: a mod is placed once per map, and around other mods
_REPOINTED: "collections.OrderedDict[tuple, bytes]" = collections.OrderedDict()
_REPOINTED_LOCK = threading.Lock()
_REPOINTED_LIMIT = 128 * 1024 * 1024
_repointed_bytes = 0


def _repointed_get(key: tuple) -> Optional[bytes]:
    with _REPOINTED_LOCK:
        out = _REPOINTED.get(key)
        if out is not None:
            _REPOINTED.move_to_end(key)
        return out


def _repointed_put(key: tuple, out: bytes) -> None:
    global _repointed_bytes
    with _REPOINTED_LOCK:
        if key in _REPOINTED:
            return
        _REPOINTED[key] = out
        _repointed_bytes += len(out)
        while _repointed_bytes > _REPOINTED_LIMIT and _REPOINTED:
            _old, dropped = _REPOINTED.popitem(last=False)
            _repointed_bytes -= len(dropped)

_bin_index_cache: Dict[Tuple[str, bytes], Dict[int, List[Tuple[int, str]]]] = {}
_bin_index_lock = threading.Lock()


def bin_index(wad_path: str, toc: dict, check=lambda: None) -> Dict[int, List[Tuple[int, str]]]:
    """{path hash: [(BIN path hash, the string naming it)]} for the BINs of a
    game WAD, kept while its table is unchanged. *check* is called as the BINs
    are read (a build's: it raises when the build is called off; nothing is
    kept then)."""
    head, raw_toc = read_head_and_toc(wad_path)
    digest = hashlib.sha1(head)
    digest.update(raw_toc)
    key = (os.path.normcase(os.path.abspath(wad_path)), digest.digest())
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
            check()
            try:
                data = decompress(chunk)
            except Exception:  # noqa: BLE001 - not a zstd chunk Rose can read: not a BIN
                continue
            for h, s in prop_strings(data, check).items():
                index.setdefault(h, []).append((bin_ph, s))
    with _bin_index_lock:
        _bin_index_cache[key] = index
    return index


def bin_hash_refs(wad_path: str, toc: dict, hashes: Set[int], check=lambda: None) -> Set[int]:
    """Of *hashes* (files' path hashes), those a BIN of a game WAD names by
    hash (a file value: the XXH64 of its path), which bin_index (names spelled
    out) does not see."""
    wanted = wanted_hashes(hashes)
    found: Set[int] = set()
    with open(wad_path, "rb") as f:
        for _bin_ph, e in toc.items():
            if e["type"] != 3 or e["usz"] > _MAX_SCANNED_BIN:
                continue
            f.seek(e["off"])
            chunk = f.read(e["csz"])
            if len(chunk) < 4 or _starts_with(chunk) != b"PROP":
                continue
            check()
            try:
                data = decompress(chunk)
            except Exception:  # noqa: BLE001 - not a zstd chunk Rose can read: not a BIN
                continue
            found.update(int(h) for _at, h in hash_offsets(data, wanted))
            if found >= hashes:
                break
    return found


_FONT_FILE = re.compile(r"\.(?:ttf|otf|ttc)$", re.I)
_FONTS_BIN = "ux/fonts"  # the game's fonts, per language
_FONT_WADS = ("UI.wad.client", "Bootstrap.windows.wad.client")  # both ship the fonts


def _font_strings(v: Value, out: Set[str]) -> None:
    if v.kind == STRING:
        text = v.data.decode("latin1")
        if _FONT_FILE.search(text):
            out.add(text)
    elif v.kind in STRUCTS and v.data is not None:
        for f in v.data.fields:
            _font_strings(f.value, out)
    elif v.kind in CONTAINERS or v.kind == OPTION:
        for item in v.data[1]:
            _font_strings(item, out)
    elif v.kind == MAP:
        for key, item in v.data[2]:
            _font_strings(key, out)
            _font_strings(item, out)


def other_language_fonts(fonts_bin: bytes, locales: Set[str]) -> List[str]:
    """The font files only other languages than *locales* (lowercase: fr_fr)
    use, by the game's own description of its fonts: a font type lists a
    default font and one per language (localeTypes). A font is another
    language's when every mention of it is in an entry of a language that is
    not the client's; a default font, a font family's, or one named anywhere
    else (the fallback for other alphabets) is not."""
    pb = PropBin.parse(fonts_bin)
    locale_types, locale_name = fnv1a("localeTypes"), fnv1a("localeName")
    used: Set[str] = set()
    others: Set[str] = set()
    for i in range(pb.object_count):
        blob = pb.objects[i].lower()
        if b".ttf" not in blob and b".otf" not in blob and b".ttc" not in blob:
            continue  # names no font: not read
        obj = decode_object(pb.classes[i], pb.objects[i])
        for field in obj.fields:
            entries = field.value.data[1] if field.name == locale_types and field.value.kind in CONTAINERS else None
            if entries is None:
                _font_strings(field.value, used)
                continue
            for entry in entries:
                named: Set[str] = set()
                _font_strings(entry, named)
                fields = {f.name: f.value for f in entry.data.fields} if entry.data is not None else {}
                locale = fields.get(locale_name)
                language = locale.data.decode("latin1").lower() if locale is not None and locale.kind == STRING else None
                (others if language is not None and language not in locales else used).update(named)
    in_use = {name.lower() for name in used}
    return sorted(name for name in others if name.lower() not in in_use)


def font_hosts(builder) -> Tuple[List[Tuple[str, int, dict, str]], Dict[Tuple[str, int], List[Tuple[str, dict]]]]:
    """The slots of the fonts this client's language never loads (several MB
    each: what a custom skin's mesh or voice pack needs), in UI.wad.client,
    with their twins in the other WAD shipping the fonts: a file hosted there
    is written in both, whichever the game reads. A font whose two copies
    differ is not borrowed. None when the fonts' description cannot be read."""
    from .build import _wkey

    wads = [w for w in (builder.game_wad(n) for n in _FONT_WADS) if w]
    locales = builder.client_locales()
    if not wads or not locales:
        return [], {}
    toc, shared = builder._slots(wads[0])
    e = toc.get(path_hash(_FONTS_BIN))
    if e is None or e["type"] != 3:
        return [], {}
    try:
        with open(wads[0], "rb") as fh:
            fh.seek(e["off"])
            chunk = fh.read(e["csz"])
        if holds_patch(chunk):
            return [], {}
        names = other_language_fonts(decompress(chunk), locales)
    except Exception as exc:  # noqa: BLE001 - no font slots, then: nothing else depends on them
        log.debug(f"[WADALIGN] The game's fonts could not be read ({exc}): no font slot is borrowed")
        return [], {}
    rows, twins = [], {}
    for name in names:
        ph = path_hash(name)
        slot = toc.get(ph)
        if slot is None or slot["type"] != 3 or slot["dup"] or slot["off"] in shared:
            continue
        same = []
        for other in wads[1:]:
            other_toc, other_shared = builder._slots(other)
            twin = other_toc.get(ph)
            if twin is None:
                continue
            if (twin["csz"], twin["usz"], twin["ck"], twin["type"], twin["dup"]) != (
                    slot["csz"], slot["usz"], slot["ck"], 3, 0) or twin["off"] in other_shared:
                same = None
                break
            same.append((other, twin))
        if same is None:
            continue
        rows.append((name, ph, slot, wads[0]))
        if same:
            twins[(_wkey(wads[0]), ph)] = same
    return rows, twins


class HostPool:
    """The slots a custom mod's files may borrow: Global.wad.client's
    (host_slots.json, checked against the game's table), plus those a placer
    adds for one package (with_slots). Rows: (path, path hash, slot, WAD)."""

    def __init__(self, global_toc: dict, shared_offsets: Set[int], wad: str = ""):
        try:
            paths = json.loads(HOST_SLOTS_FILE.read_text(encoding="utf-8"))["slots"]
        except (OSError, ValueError, KeyError) as e:
            log.warning(f"[WADALIGN] No borrowable slots ({e}): files that do not fit are left out")
            paths = []
        self.slots: List[Tuple[str, int, dict, str]] = []
        for p in paths:
            ph = path_hash(p)
            e = global_toc.get(ph)
            if e and e["type"] == 3 and not e["dup"] and e["off"] not in shared_offsets:
                self.slots.append((p, ph, e, wad))
        # The slots every package may take, split in two sides by their path's
        # hash: a champion's mods (skins) take theirs from one, the others from
        # the other, so two placements made apart (plans.py) do not take the
        # same slot. A slot added for one package (with_slots) has no side.
        self.shared: Set[Tuple[str, int]] = {(r[3], r[1]) for r in self.slots}
        # A slot's twins: the same file at the same path in other WADs (the
        # game ships its fonts in two). What is written in one goes in them all
        self.twins: Dict[Tuple[str, int], List[Tuple[str, dict]]] = {}
        self._index()

    def with_slots(self, extra: List[Tuple[str, int, dict, str]],
                   twins: Optional[Dict[Tuple[str, int], List[Tuple[str, dict]]]] = None,
                   shared: bool = False) -> "HostPool":
        """This pool and *extra* slots (zstd or uncompressed), with their
        *twins* ({(WAD, path hash): [(WAD, slot)]}). *shared*: every package
        may take them (they get a side); else they are one package's own."""
        pool = object.__new__(HostPool)
        known = {(r[3], r[1]) for r in self.slots}
        added = [r for r in extra if (r[3], r[1]) not in known]
        pool.slots = self.slots + added
        pool.shared = self.shared | ({(r[3], r[1]) for r in added} if shared else set())
        pool.twins = {**self.twins, **(twins or {})}
        pool._index()
        return pool

    def on_side(self, wad: str, ph: int, side: int) -> bool:
        """Whether a package of *side* takes this slot first: its own (added
        for it), or a shared one of its side."""
        return (wad, ph) not in self.shared or (ph >> 3) & 1 == side

    def _index(self) -> None:
        self.slots.sort(key=lambda r: (r[2]["usz"], r[2]["csz"]))
        # (slot, its budget for a frame) by extension, each sorted by size
        self._by_ext: Dict[str, Tuple[List[int], List[Tuple[str, int, dict, str, int]]]] = {}
        groups: Dict[str, List[Tuple[str, int, dict, str, int]]] = {"": []}
        for p, ph, e, wad in self.slots:
            row = (p, ph, e, wad, prefix_budget(e["csz"]) if e["type"] == 3 else 0)
            groups[""].append(row)
            groups.setdefault(p.rsplit(".", 1)[-1].lower(), []).append(row)
        for ext, rows in groups.items():
            self._by_ext[ext] = ([r[2]["usz"] for r in rows], rows)

    def candidates(self, size: int, frame_len: int, free, ext: Optional[str] = None,
                   head: bytes = b"", side: Optional[int] = None) -> Iterable[Tuple[str, int, dict, str]]:
        """Free slots (*free*(WAD, path hash)) that hold *size* bytes whose frame
        is *frame_len* bytes, smallest first: those of extension *ext* first,
        then any other. An uncompressed slot holds the file itself, when its
        kind (*head*: its first bytes) allows it (raw_slot_takes). With a
        *side*, the slots of that side come first, the other side's only after
        (when its own has none left that holds the file)."""
        need = frame_len + 8
        order = ([ext] if ext and ext in self._by_ext else []) + [""]
        for own in ((True, False) if side is not None else (None,)):
            for n, key in enumerate(order):
                sizes, rows = self._by_ext[key]
                for p, ph, e, wad, budget in rows[bisect.bisect_left(sizes, size):]:
                    if n and ext and p.lower().endswith("." + ext):
                        continue
                    if own is not None and self.on_side(wad, ph, side) != own:
                        continue
                    if e["type"] == 0:
                        if head[:4] in _RAW_UNSAFE or size + RAW_ROOM > e["usz"]:
                            continue
                    elif budget < need:
                        continue
                    if free(wad, ph):
                        yield p, ph, e, wad


def _is_sound_pack(data: bytes) -> bool:
    """A Wwise pack of sounds (.wpk): "r3d2", then its version (an animation
    or a mesh of the same first bytes goes on with letters)."""
    return data[:4] == b"r3d2" and not data[4:8].isalpha()


def _host_order(data: bytes) -> Tuple[int, int]:
    """The order hosted files are given slots in. Banks first: only a slot of
    their kind takes them. Then what the model shows (textures, meshes,
    animations), then the packs of sounds: only a few slots hold a file of
    several MB, and a model missing a texture is broken where a missing voice
    is silent. Within each, the biggest first: it has the fewest slots that
    hold it, and each file takes the smallest that does."""
    kind = 0 if data[:4] == b"BKHD" else 2 if _is_sound_pack(data) else 1
    return kind, -len(data)


class DeferredMisfit(ValueError):
    """A hosted file did not fit the slot chosen for it: the package is placed
    again with each hosted file made, and its slot checked, one by one."""


class ModPlacer:
    """Places one custom mod for a PatchBuilder: what it would write, and the
    slots it takes (the builder keeps them only when the whole mod is placed)."""

    def __init__(self, builder, used_pool: Set[int], used_slots: Set[Tuple[str, int]], label: str,
                 defer: bool = True):
        self.b = builder
        self.defer = defer  # hosted files' bytes made at the end, in parallel
        self.used_pool = used_pool
        self.used_slots = used_slots
        self.held_by_others: Set[Tuple[str, int]] = set()  # its files a package placed before it changes
        self.label = label
        self.chunks: List[Tuple[str, dict, bytes]] = []
        # Hosted files whose slot is chosen and whose bytes are made at the end,
        # in parallel: (WAD, slot, payload, key, dummy index, the slot's path hash)
        self._deferred: List[Tuple[str, dict, bytes, str, int, int]] = []
        self._frames: Dict[bytes, int] = {}  # sha256 -> length of the file's level-3 frame
        # The map's main BIN as this mod leaves it (the builder's until then),
        # and whether GameData rebuilt it (it is then placed with its particle
        # definitions hosted, see PatchBuilder.patch)
        self.map_bin = builder.map_bin
        self.map_rebuilt = False
        # The slots this package may borrow: the builder's, and those place()
        # adds for it (the files the skins it replaces no longer name)
        self._pool: Optional[HostPool] = None
        # Which side of the shared slots it takes first (HostPool): 0 for a
        # champion's mod, 1 for any other (and for the map's BIN)
        self.side = 1
        # Sound bank slots of its champions that its skins do not reach (other
        # skins' banks): lent to its banks only (_host_bank)
        self._lent_banks: List[Tuple[str, int, dict, str]] = []

    # -- helpers

    def _hosts(self) -> HostPool:
        return self._pool if self._pool is not None else self.b.host_pool()

    def _free(self, wad: str, ph: int) -> bool:
        """Whether no package took this borrowable slot: Global's are kept by
        path hash (used_pool), any other WAD's with the slots written in place."""
        from .build import _wkey

        if not wad or _wkey(wad) == _wkey(self.b.global_wad):
            return ph not in self.used_pool
        if (_wkey(wad), ph) in self.used_slots:
            return False
        # Its twins are written with it (a font is in two WADs): they must be free too
        return all((_wkey(twin_wad), ph) not in self.used_slots
                   for twin_wad, _slot in self._hosts().twins.get((_wkey(wad), ph), ()))

    def _claim(self, wad: str, ph: int) -> None:
        from .build import _wkey

        if not wad or _wkey(wad) == _wkey(self.b.global_wad):
            self.used_pool.add(ph)
        else:
            self.used_slots.add((_wkey(wad), ph))
            for twin_wad, _slot in self._hosts().twins.get((_wkey(wad), ph), ()):
                self.used_slots.add((_wkey(twin_wad), ph))

    def _write_twins(self, wad: str, ph: int, aligned: bytes) -> None:
        """The bytes written in a borrowed slot, in its twins too."""
        from .build import _wkey

        for twin_wad, twin_slot in self._hosts().twins.get((_wkey(wad), ph), ()) if wad else ():
            self.chunks.append((twin_wad, twin_slot, aligned))


    def _take(self, wad: str, ph: int) -> bool:
        from .build import _wkey

        key = (_wkey(wad), ph)
        if key in self.used_slots:
            self.held_by_others.add(key)
            return False
        self.used_slots.add(key)
        return True

    def _write(self, wad: str, slot: dict, payload: bytes, key: str, dummy_index: int = 100,
               thorough: bool = False) -> None:
        self.chunks.append((wad, slot, self._made(slot, payload, key, dummy_index, thorough)))

    def _made(self, slot: dict, payload: bytes, key: str, dummy_index: int, thorough: bool = False) -> bytes:
        """*payload*'s bytes for *slot*: raw in an uncompressed slot, else as a
        padded zstd frame aligned to the slot (ValueError: it does not fit).
        *thorough*: a big file tries the slow levels too (a file that has no
        other place than this slot: the game's own was compressed that hard)."""
        if slot["type"] == 0:
            if payload[:4] == b"BKHD":  # its own slot: the bank keeps its ID
                return self.b.chunks.aligned_raw_bnk(payload, slot, None, key)
            if not raw_slot_takes(payload, slot["usz"]):
                raise ValueError(f"{key}: an uncompressed slot does not take this file")
            return self.b.chunks.aligned_raw(payload, slot, key)
        # A big file only tries the fast levels: the slower ones take seconds,
        # and a file that does not fit then is hosted instead
        big = len(payload) >= _FAST_ONLY_ABOVE
        max_level = 22 if thorough or not big else 9
        # Compressed with the settings for the file's own size: the padding then adds a few bytes
        return self.b.chunks.aligned(pad_payload(payload, slot["usz"], dummy_index), slot, key,
                                     min_level=19 if thorough and big else 3,
                                     zero_filler=True, max_level=max_level, size_hint=len(payload))[0]

    def _fits(self, slot: dict, data: bytes) -> bool:
        return slot["type"] == 3 and len(data) <= slot["usz"]

    def _frame_len(self, data: bytes) -> int:
        digest = hashlib.sha256(data).digest()
        if digest not in self._frames:
            self._frames[digest] = len(make_frame(data, 3, len(data)))
        return self._frames[digest]

    def _measure(self, datas: List[bytes]) -> None:
        """The frame lengths of many files at once (zstd works in parallel)."""
        todo = {hashlib.sha256(d).digest(): d for d in datas}
        todo = {k: d for k, d in todo.items() if k not in self._frames}
        if len(todo) < 4:
            return
        with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
            for k, n in zip(todo, pool.map(lambda d: len(make_frame(d, 3, len(d))), todo.values())):
                self._frames[k] = n

    def _host_later(self, data: bytes, key: str, ext: Optional[str] = None) -> Optional[str]:
        """A borrowed slot for *data*, its bytes made later (finish): its path,
        or None when none holds it. The slot is one its padded frame surely fits."""
        if not self.defer:
            return self._host(data, key, ext)
        frame_len = self._frame_len(data)
        dummy_index = 1000 * (len(self.chunks) + len(self._deferred) + 1)
        for path, ph, slot, wad in self._hosts().candidates(len(data), frame_len, self._free, ext, data[:4],
                                                             self.side):
            # Zero padding adds a few bytes per 128 KiB block, and changes how the
            # file's last block compresses (at most 216 B over 3,800 mods' files)
            margin = 512 + 8 * ((slot["usz"] - len(data)) // (128 * 1024) + 1)
            if slot["type"] == 3 and prefix_budget(slot["csz"]) < frame_len + 8 + margin:
                continue
            self._claim(wad, ph)
            self._deferred.append((wad or self.b.global_wad, slot, data, f"{key}|{ph}", dummy_index, ph))
            return path
        return None

    def finish(self) -> None:
        """Makes the deferred hosted files' bytes, in parallel."""
        jobs, self._deferred = self._deferred, []
        if not jobs:
            return

        def make(job):
            _wad, slot, data, key, dummy_index, _ph = job
            return self._made(slot, data, key, dummy_index)
        try:
            with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
                made = list(pool.map(make, jobs))
        except ValueError as e:
            raise DeferredMisfit(str(e)) from e
        for (wad, slot, _data, _key, _di, ph), aligned in zip(jobs, made):
            self.chunks.append((wad, slot, aligned))
            self._write_twins(wad, ph, aligned)

    def _host(self, data: bytes, key: str, ext: Optional[str] = None) -> Optional[str]:
        """Write *data* into a borrowed slot; its path, or None when none holds it.
        A slot of the file's own extension (*ext*) is preferred."""
        frame_len = self._frame_len(data)  # a slot that holds this always takes the file
        # Its padding objects never share a path with the BIN linking it, nor a sibling part
        dummy_index = 1000 * (len(self.chunks) + 1)
        for path, ph, slot, wad in self._hosts().candidates(len(data), frame_len, self._free, ext, data[:4],
                                                             self.side):
            try:
                self._write(wad or self.b.global_wad, slot, data, f"{key}|{ph}", dummy_index)
            except ValueError:
                continue  # its compressed bytes do not fit this one
            self._claim(wad, ph)
            self._write_twins(wad, ph, self.chunks[-1][2])
            return path
        return None

    def _report_unplaced(self, unplaced: List[Tuple[ModFile, str]]) -> None:
        """Files that replace a game file, nothing names, and their own slot
        does not take: left out. One of a champion's WAD that no BIN of the
        game names either, by name or by hash, is a file the game does not
        use: leaving it out changes nothing in game, and it is not told as a
        missing part."""
        by_wad: Dict[str, Set[int]] = {}
        for f, wad in unplaced:
            if "champions" in os.path.normcase(wad).split(os.sep):
                by_wad.setdefault(wad, set()).add(f.ph)
        used: Set[Tuple[str, int]] = set()
        for wad, hashes in by_wad.items():
            for w in [wad] + ([self.b.base_wad(wad)] if self.b.base_wad(wad) else []):
                toc = self.b._slots(w)[0]
                named = {ph for ph in hashes if bin_index(w, toc, self.b.check).get(ph)}
                used.update((self._wkey(wad), ph) for ph in named | bin_hash_refs(w, toc, hashes - named, self.b.check))
        for f, wad in unplaced:
            if wad in by_wad and (self._wkey(wad), f.ph) not in used:
                log.debug(f"[WADALIGN] {self.label}: left out {f.ph:#018x}: it does not fit, and the game uses it nowhere")
            else:
                log.warning(f"[WADALIGN] {self.label}: left out {f.ph:#018x}: it does not fit and nothing names it")

    def _host_smaller(self, data: bytes, key: str, name: str, ext: Optional[str]) -> Optional[str]:
        """A borrowed slot for a smaller size of the texture *data* (its largest
        sizes left out), when no slot holds it whole; None otherwise."""
        for smaller, w, h in smaller_textures(data):
            host = self._host_file(smaller, key, name, ext)
            if host is not None:
                log.info(f"[WADALIGN] {self.label}: {name} too big for any slot: written at {w}x{h} "
                         "(at a lower resolution)")
                return host
        return None

    def _host_file(self, data: bytes, key: str, name: str, ext: Optional[str]) -> Optional[str]:
        """A borrowed slot for the file *name*: a Wwise bank's is one of its kind
        (_host_bank) and nothing else. In game, an events bank in a slot of
        another kind loaded no event, and an audio bank in a font's slot played
        no sound, the game's own banks included."""
        if data[:4] == b"BKHD":
            return self._host_bank(data, name, "mod|bank")
        return self._host_later(data, key, ext)

    def _host_bank(self, data: bytes, name: str, key: str) -> Optional[str]:
        """A Wwise bank in a borrowed slot of its kind (_bank_kind), the smallest
        that holds it: the slot of the same file name first (the one its skin
        frees), then the others its skins free, then other skins' of its
        champion (nothing loads them while its skin is played), then those the
        map lends (MAP_EVENTS_DONORS: an events bank's slot, or for an audio
        bank the audio bank beside it). Under another name the bank is renamed
        as Wwise would have built it there. An uncompressed slot, as audio
        banks' are, takes it with its header padded (ChunkMaker.aligned_raw_bnk).
        Its path, or None when none holds it."""
        from .build import MAP_EVENTS_DONORS

        kind = _bank_kind(name)
        base = name.lower().rsplit("/", 1)[-1]
        tiers: List[Tuple[int, Tuple[str, int, dict, str]]] = []
        tiers += [(0, r) for r in self._hosts().slots if r[0].lower().endswith(kind)]
        tiers += [(1, r) for r in self._lent_banks if r[0].lower().endswith(kind)]
        if kind in _BANK_KINDS:
            for rel, path in MAP_EVENTS_DONORS.get(self.b.map_id, []):
                path = path[:-len("_events.bnk")] + kind
                wad = os.path.abspath(os.path.join(self.b.final_dir, rel))
                if not os.path.exists(wad):
                    continue
                toc, shared = self.b._slots(wad)
                e = toc.get(path_hash(path))
                if e and not e["dup"] and e["off"] not in shared:
                    tiers.append((2, (path, path_hash(path), e, wad)))
        tiers = [(tier, r) for tier, r in tiers if r[2]["type"] in (0, 3) and r[2]["usz"] >= len(data)]
        tiers.sort(key=lambda tr: (tr[1][0].lower().rsplit("/", 1)[-1] != base, tr[0], tr[1][2]["usz"]))
        for tier, (path, ph, slot, wad) in tiers:
            if tier == 2:
                self.b.map_dependent = True  # a slot this map lends: another map's differ
            if not self._free(wad, ph):
                continue
            try:
                if slot["type"] == 0:
                    aligned = self.b.chunks.aligned_raw_bnk(data, slot, path, f"{key}|{ph}")
                else:
                    aligned = self.b.chunks.aligned_bnk(data, slot, path, f"{key}|{ph}")[0]
            except ValueError:
                continue  # it does not fit this one
            self._claim(wad, ph)
            self.chunks.append((wad or self.b.global_wad, slot, aligned))
            return path
        self.b.map_dependent = True  # left out here: another map may lend a slot that holds it
        return None

    def _place_bin(self, wad: str, ph: int, slot: dict, data: bytes) -> bool:
        """A BIN at its own path: in its slot, or with part of its objects hosted
        in Global and linked from it (see place_hosted)."""
        if not self._take(wad, ph):
            log.warning(f"[WADALIGN] {self.label}: another mod already changes {ph:#018x}")
            return False
        if self.place_hosted(wad, ph, slot, data):
            return True
        why = ("no slot holds it" if links_borrowed_files(wad)
               else "it does not fit its slot, and the game cannot load an interface BIN in parts")
        log.warning(f"[WADALIGN] {self.label}: left out BIN {ph:#018x} ({len(data):,} B): {why}")
        return False

    def place_hosted(self, wad: str, ph: int, slot: dict, data: bytes) -> bool:
        """Writes a BIN to its slot, hosting objects in Global when it does not fit:

        1. the whole BIN in its own slot;
        2. its particle definitions (VfxSystemDefinitionData) hosted, every other
           object kept in its own slot: a map's BIN must keep its map skins and
           game modes there (the game reads them before it follows links), and
           particle definitions are most of its size;
        3. its biggest objects hosted, until the rest fits;
        4. every object hosted, its slot only linking them (not for a map's BIN).

        Never the interface's (links_borrowed_files)."""
        try:
            self._write(wad, slot, data, f"mod|bin|{ph}")
            return True
        except ValueError:
            pass
        if not links_borrowed_files(wad):
            return False
        pb = PropBin.parse(data)
        objects = list(zip(pb.classes, pb.objects))
        movable = [i for i, (c, _o) in enumerate(objects) if c not in _KEEP_IN_PLACE]
        plans = []
        vfx = [i for i in movable if objects[i][0] == VFX_CLASS]
        if vfx:
            plans.append(vfx)
        by_size = sorted(movable, key=lambda i: -len(objects[i][1]))
        moved, size = [], 0
        rest = sum(len(o) + 8 for _c, o in objects)
        for i in by_size:
            if rest - size <= slot["usz"] * 0.8 and moved:
                break
            moved.append(i)
            size += len(objects[i][1]) + 8
        if moved and sorted(moved) != sorted(vfx):
            plans.append(moved)
        if ph not in MAP_BINS:
            plans.append(list(range(len(objects))))
        for plan in plans:
            self.b.check()
            if self._host_objects(wad, ph, slot, pb, objects, set(plan)):
                return True
        return False

    def _host_objects(self, wad: str, ph: int, slot: dict, pb: PropBin, objects, hosted: Set[int]) -> bool:
        from .build import split_prop

        # The first part carries the BIN's own links: they still load first
        part_bin = PropBin(pb.version, list(pb.dependencies), [objects[i][0] for i in sorted(hosted)],
                           [objects[i][1] for i in sorted(hosted)]).to_bytes()
        keep = [o for i, o in enumerate(objects) if i not in hosted]
        for parts in range(1, min(8, len(hosted)) + 1):
            taken = (set(self.used_pool), set(self.used_slots))
            written = len(self.chunks)
            links = []
            for part in split_prop(part_bin, parts):
                host = self._host(part, f"mod|binpart|{ph}")
                if host is None:
                    break
                links.append(host)
            else:
                # Linked files load before the BIN's own objects, in order
                deps = [h.encode("latin1") for h in links]
                stub = PropBin(pb.version, deps, [c for c, _o in keep], [o for _c, o in keep]).to_bytes()
                try:
                    self._write(wad, slot, stub, f"mod|stub|{ph}")
                    log.debug(f"[WADALIGN] {self.label}: BIN {ph:#018x}: {len(hosted)} object(s) in "
                              f"{len(links)} borrowed slot(s), {len(keep)} in its own")
                    return True
                except ValueError:
                    # What stays does not fit its slot: more parts only add links
                    self._restore(taken)
                    del self.chunks[written:]
                    return False
            self._restore(taken)
            del self.chunks[written:]
        return False

    def _restore(self, taken: Tuple[Set[int], Set[Tuple[str, int]]]) -> None:
        """The borrowed and written slots back to what *taken* noted."""
        self.used_pool.clear()
        self.used_pool.update(taken[0])
        self.used_slots.clear()
        self.used_slots.update(taken[1])

    def _borrowed_from_game(self, mod_names: Dict[int, str], files: List[ModFile],
                            targets: Dict[str, Tuple[dict, Set[int]]]) -> List[ModFile]:
        from .objindex import find_files, read_file

        if not targets:
            return []
        have = {f.ph for f in files}
        for wad in targets:
            have |= set(self.b._slots(wad)[0])
        have |= set(self.b._slots(self.b.global_wad)[0])
        missing = {h for h, s in mod_names.items() if h not in have and "." in s.rsplit("/", 1)[-1]}
        if not missing:
            return []
        # Only other champions' WADs: the game loads the mod's own champion's
        # (every language), the map's and Global
        def champion(w: str) -> Optional[str]:
            parts = os.path.normcase(w).split(os.sep)
            return os.path.basename(w).split(".")[0].lower() if "champions" in parts else None
        mine = {champion(w) for w in targets} - {None}
        others = [w for w in self.b.game_index().wads() if champion(w) not in mine | {None}]
        home = next(iter(targets))
        out = []
        for h, wad in find_files(others, missing).items():
            data = read_file(wad, h)
            if data is not None:
                out.append(ModFile(os.path.basename(home), h, data))
        if out:
            log.info(f"[WADALIGN] {self.label}: {len(out)} file(s) it names come from other game WADs: brought along")
        return out

    # -- files the game already has, and slots a replaced skin frees

    def _same_as_own(self, located: List[Tuple[ModFile, str, dict]]) -> Set[Tuple[str, int]]:
        """(WAD, path hash) of the files whose bytes are the game's own at their path."""
        out: Set[Tuple[str, int]] = set()
        by_wad: Dict[str, List[Tuple[ModFile, dict]]] = {}
        for f, wad, slot in located:
            if slot["usz"] == len(f.data) and slot["type"] in (0, 3):
                by_wad.setdefault(wad, []).append((f, slot))
        for wad, items in by_wad.items():
            with open(wad, "rb") as fh:
                for f, slot in sorted(items, key=lambda r: r[1]["off"]):
                    fh.seek(slot["off"])
                    chunk = fh.read(slot["csz"])
                    if slot["type"] == 0:
                        # An empty bank made for another language is the game's own (_same_empty_bank)
                        same = chunk == f.data or _same_empty_bank(f.data, chunk)
                    else:
                        same = (not holds_patch(chunk) and _starts_with(chunk, 64) == f.data[:64]
                                and decompress(chunk) == f.data)
                    if same:
                        out.add((self._wkey(wad), f.ph))
        return out

    def _copy_wads(self, targets: Dict[str, Tuple[dict, Set[int]]], champions: Set[str]) -> List[str]:
        """The WADs whose files a mod's copies are looked for in: those it goes
        in, their language's base WAD, its champions' every WAD (their voices
        are in a language's), and Global (all loaded with them)."""
        wads = list(targets)
        for w in targets:
            base = self.b.base_wad(w)
            if base:
                wads.append(base)
        for champion_wads in self.b.champion_wads(champions).values():
            wads += champion_wads
        wads.append(self.b.global_wad)
        return list(dict.fromkeys(os.path.abspath(w) for w in wads))

    def _game_copies(self, files: List[ModFile], wads: List[str],
                     mine: Set[Tuple[str, int]] = frozenset()) -> Dict[int, Tuple[str, int]]:
        """{path hash: (game WAD, path hash)} of the *files* byte-identical to
        a file of *wads* at another path: one this build took, or *mine* (the
        files this package replaces), is no copy to point at. A borrowable one
        is, once reserved (_reserve)."""
        by_size: Dict[int, List[ModFile]] = {}
        for f in files:
            by_size.setdefault(len(f.data), []).append(f)
        if not by_size:
            return {}
        found: Dict[int, Tuple[str, int]] = {}
        for wad in wads:
            toc, _shared = self.b._slots(wad)
            wkey = self._wkey(wad)
            is_global = wkey == self._wkey(self.b.global_wad)
            wanted = sorted(((ph, e) for ph, e in toc.items() if e["usz"] in by_size and e["type"] in (0, 3, 4)
                             and (wkey, ph) not in self.used_slots and (wkey, ph) not in mine
                             and not (is_global and ph in self.used_pool)),
                            key=lambda r: r[1]["off"])
            if not wanted:
                continue
            with open(wad, "rb") as fh:
                for n, (ph, e) in enumerate(wanted):
                    if n % 256 == 0:
                        self.b.check()
                    cands = [f for f in by_size[e["usz"]] if f.ph not in found and f.ph != ph]
                    if not cands:
                        continue
                    fh.seek(e["off"])
                    chunk = fh.read(e["csz"])
                    if e["type"] == 3 and holds_patch(chunk):
                        continue
                    try:
                        head = read_wad_entry_prefix(wad, e, chunk, 64, str(self.b.final_dir))
                    except (zstandard.ZstdError, ValueError):
                        continue
                    for f in cands:
                        if _same_empty_bank(f.data, head):
                            found[f.ph] = (wad, ph)
                    cands = [f for f in cands if f.data[:64] == head and f.ph not in found]
                    if not cands:
                        continue
                    try:
                        data = read_wad_entry(wad, e, chunk, str(self.b.final_dir))
                    except (zstandard.ZstdError, ValueError):
                        continue
                    for f in cands:
                        if f.data == data:
                            found[f.ph] = (wad, ph)
        return found

    def _reserve(self, wad: str, ph: int) -> None:
        """A game file this package points at instead of writing it: no other
        package writes its slot in this build, nor in one reusing this
        placement (it is among the slots the placement takes)."""
        if self._wkey(wad) == self._wkey(self.b.global_wad):
            self.used_pool.add(ph)
        else:
            self.used_slots.add((self._wkey(wad), ph))

    def _lendable(self) -> Set[Tuple[str, int]]:
        """(WAD, path hash) of every slot a package may borrow, their twins too."""
        hosts = self._hosts()
        out = {(self._wkey(r[3] or self.b.global_wad), r[1]) for r in hosts.slots}
        for (_wkey, ph), twins in hosts.twins.items():
            out.update((self._wkey(twin_wad), ph) for twin_wad, _slot in twins)
        return out

    def _game_name(self, wad: str, ph: int) -> Optional[str]:
        """The path a BIN of *wad*, or of its language's base WAD, names the
        file *ph* by (Global's BINs are not searched: too many to read for a name)."""
        if self._wkey(wad) == self._wkey(self.b.global_wad):
            return None
        for w in (wad, self.b.base_wad(wad)):
            refs = bin_index(w, self.b._slots(w)[0], self.b.check).get(ph) if w else None
            if refs:
                return refs[0][1]
        return None

    def _freed_slots(self, mod: Dict[int, bytes], follow: Dict[int, int],
                     champions: Set[str]) -> Tuple[List[Tuple[str, int, dict, str]], List[Tuple[str, int, dict, str]]]:
        """Slots of a champion's WADs the game's versions of the skin BINs this
        mod replaces name (through their links and references), and its own
        versions do not: nothing loads them while its skin is played. Only
        files named by path (a BIN names a moved file by its new path), never
        BINs, and only slots no package took. *follow*: the mod's copies of
        game files, and the game files they stand for.

        With them, the sound bank slots of the same WADs that its versions do
        not reach either (other skins' banks, as the skin rules lend): kept
        apart, for its banks only."""
        out: List[Tuple[str, int, dict, str]] = []
        lent: List[Tuple[str, int, dict, str]] = []
        for champion, wads in self.b.champion_wads(champions).items():
            roots = [h for n in range(256)
                     if (h := path_hash(f"data/characters/{champion}/skins/skin{n}.bin")) in mod]
            if not roots:
                continue
            scan = wads + [self.b.global_wad]
            tocs = [(w, self.b._slots(w)[0]) for w in scan]
            known: Set[int] = set(mod)
            for _w, toc in tocs:
                known.update(toc)
            game_bins: Dict[int, Optional[bytes]] = {}

            def game_bin(ph: int) -> Optional[bytes]:
                if ph not in game_bins:
                    game_bins[ph] = None
                    for w, toc in tocs:
                        e = toc.get(ph)
                        if e is None:
                            continue
                        if e["type"] == 3 and e["usz"] <= _MAX_SCANNED_BIN:
                            with open(w, "rb") as fh:
                                fh.seek(e["off"])
                                chunk = fh.read(e["csz"])
                            if _starts_with(chunk) == b"PROP" and not holds_patch(chunk):
                                game_bins[ph] = decompress(chunk)
                        break
                return game_bins[ph]

            def mod_bin(ph: int) -> Optional[bytes]:
                if ph in mod:
                    return mod[ph] if mod[ph][:4] == b"PROP" else None
                return game_bin(ph)
            before, names = _reach(roots, game_bin, known, {}, self.b.check)
            after, _ = _reach(roots, mod_bin, known, follow, self.b.check)
            for w in wads:
                toc, shared = self.b._slots(w)
                for ph in before - after:
                    e, name = toc.get(ph), names.get(ph)
                    if (e is None or name is None or name.lower().endswith(".bin") or ph in mod
                            or e["dup"] or e["off"] in shared or e["type"] not in (0, 3)
                            or (self._wkey(w), ph) in self.used_slots):
                        continue
                    out.append((name, ph, e, w))
            # Other skins' banks: named by the champion's BINs, reached by none of its versions
            named: Dict[int, str] = {}
            for w in wads:
                for ph, refs in bin_index(w, self.b._slots(w)[0], self.b.check).items():
                    named.setdefault(ph, refs[0][1])
            freed_here = {(r[3], r[1]) for r in out}
            for w in wads:
                toc, shared = self.b._slots(w)
                for ph, e in toc.items():
                    name = named.get(ph)
                    if (name is None or not name.lower().endswith(_BANK_KINDS) or ph in after or ph in mod
                            or (w, ph) in freed_here or e["dup"] or e["off"] in shared or e["type"] not in (0, 3)
                            or (self._wkey(w), ph) in self.used_slots):
                        continue
                    lent.append((name, ph, e, w))
        return out, lent


    # -- GameData

    def apply_gamedata(self, path: Path, files: List[ModFile], which: str = "all") -> List[ModFile]:
        """*files* with the BINs the package's GameData edits: its own copy of a
        BIN when it has one, else the game's. The map's main BIN goes to the
        builder's (self.map_bin): skins edit it too.

        *which* limits the edits to the package's own files ("own") or to the
        game's BINs it does not carry ("game"): a skin's own are edited before
        the skin is placed, the game's after it.
        """
        from .gamedata import apply_edits, entry_hash, read_declarations

        try:
            modules = read_declarations(path)
        except (ValueError, KeyError, zipfile.BadZipFile) as e:
            log.warning(f"[WADALIGN] {self.label}: its GameData cannot be read ({e}): not applied")
            return files
        if not modules:
            return files
        own = {(f.wad.lower(), f.ph): f for f in files}
        mod_wads = [w for w in (self.b.game_wad(f.wad) for f in files) if w]
        index = self.b.game_index()
        reader = self.b.game_reader()
        # The edits of each BIN: (game WAD, chunk) -> [(where, body)], in order
        jobs: Dict[Tuple[str, int], List[Tuple[str, dict]]] = {}
        for m in modules:
            if m.target is not None:
                ph = m.target_hash()
                holders = [w for w in dict.fromkeys(mod_wads) if ph in self.b._slots(w)[0]]
                if not holders:  # the first game WAD holding it
                    holders = [w for w in [next((w for w in index.wads() if ph in self.b._slots(w)[0]), None)] if w]
                if not holders:
                    log.info(f"[WADALIGN] {self.label}: GameData {m.label}: the game has no {m.target}")
                    continue
                for wad in holders:
                    jobs.setdefault((wad, ph), []).extend((m.label, body) for body in m.edits)
            else:
                for name, body in (m.entries or {}).items():
                    declaring = list(index.declaring(entry_hash(name), mod_wads))
                    if not declaring:
                        log.info(f"[WADALIGN] {self.label}: GameData {m.label}: no BIN declares {name}")
                    for wad, ph in declaring:
                        jobs.setdefault((wad, ph), []).append((m.label, {name: body}))
        out = list(files)
        for (wad, ph), bodies in jobs.items():
            self.b.check()
            wname = os.path.basename(wad)
            mine = own.get((wname.lower(), ph))
            if (which == "own" and mine is None) or (which == "game" and mine is not None):
                continue
            active = self._is_map_bin(wad, ph)
            if mine is not None:
                base = mine.data
            elif active and self.map_bin is not None:
                base = self.map_bin[3]
            else:
                base = reader.read_bin(wad, ph)
                if base is None:
                    log.warning(f"[WADALIGN] {self.label}: GameData: {wname} {ph:#018x} holds a patch: not applied")
                    continue

            def read_entry(h: int, first=[wad] + mod_wads):
                return reader.entry(h, first)
            edited, report = apply_edits(base, bodies, read_entry)
            for skipped in report.skipped[:20]:
                log.info(f"[WADALIGN] {self.label}: GameData {skipped}")
            if len(report.skipped) > 20:
                log.info(f"[WADALIGN] {self.label}: GameData: {len(report.skipped) - 20} more edit(s) skipped")
            if edited == base:
                continue
            log.info(f"[WADALIGN] {self.label}: GameData edited {wname} {ph:#018x}: "
                     f"{report.properties} propert(y/ies), {report.links} link(s)"
                     + (f", {report.objects} object(s) created or removed" if report.objects else ""))
            if active and mine is None:
                self._set_map_bin(wad, ph, edited)
            else:
                if mine is not None:
                    out.remove(mine)
                out.append(ModFile(wname, ph, edited))
        return out

    def _is_map_bin(self, wad: str, ph: int) -> bool:
        """Whether (wad, ph) is the main BIN of the map this game is on."""
        if self.b.map_id is None:
            return False
        name = f"data/maps/shipping/map{self.b.map_id}/map{self.b.map_id}.bin"
        return ph == path_hash(name) and os.path.basename(wad).lower() == f"map{self.b.map_id}.wad.client"

    def _set_map_bin(self, wad: str, ph: int, data: bytes) -> None:
        if self.map_bin is None:
            slot = self.b._slots(wad)[0][ph]
            with open(wad, "rb") as fh:
                fh.seek(slot["off"])
                game_bin = decompress(fh.read(slot["csz"]))
            self.map_bin = (wad, slot, game_bin, game_bin)
        self.map_bin = (self.map_bin[0], self.map_bin[1], self.map_bin[2], data)
        self.map_rebuilt = True

    # -- the mod

    def place(self, files: List[ModFile]) -> None:
        # Where each file goes: (game WAD path, its table, the slot) per file
        targets: Dict[str, Tuple[dict, Set[int]]] = {}
        located: List[Tuple[ModFile, str, dict]] = []
        new: List[ModFile] = []  # files at paths the game does not have
        blocked: Set[Tuple[str, int]] = set()  # files whose own slot cannot take them
        champions: Set[str] = set()  # those whose WADs it goes in
        other_maps = 0  # its files for the WADs of maps this game is not on
        siblings: Dict[str, Tuple[dict, Set[int]]] = {}  # the tables of WADs looked in for a path
        for f in files:
            wad = self.b.game_wad(f.wad)
            if wad is None:
                log.info(f"[WADALIGN] {self.label}: the game has no {f.wad}: its files are left out")
                continue
            # Another map's WADs are not loaded in this game: placing its files
            # there would only take slots this map's files need (an announcer
            # ships its banks for every map)
            of_map = _MAP_WAD.match(os.path.basename(wad))
            if of_map:
                self.b.map_dependent = True  # a map's own file: placed on that map only
            if of_map and self.b.map_id is not None and int(of_map.group("map")) != self.b.map_id:
                other_maps += 1
                continue
            if "champions" in os.path.normcase(wad).split(os.sep):
                champions.add(os.path.basename(wad).split(".")[0].lower())
            if wad not in targets:
                targets[wad] = self.b._slots(wad)
            toc, shared = targets[wad]
            slot = toc.get(f.ph)
            if slot is None:
                # The game may have this path in another of the champion's (or
                # the map's) WADs: a mod often packs the voices with the rest,
                # where the game keeps them in the language's WAD. Its own slot
                # is there
                for other in self.b.sibling_wads(wad):
                    if other not in siblings:
                        siblings[other] = self.b._slots(other)
                    if f.ph in siblings[other][0]:
                        wad = other
                        targets.setdefault(wad, siblings[other])
                        toc, shared = targets[wad]
                        slot = toc[f.ph]
                        break
            if slot is None:
                new.append(f)
                continue
            if slot["dup"] or slot["off"] in shared or slot["type"] != 3:
                # Its own slot cannot take it (others share its data, or it is
                # stored uncompressed): it is hosted, and what names it pointed there
                if f.data[:4] == b"PROP":
                    new.append(f)
                    continue
                blocked.add((self._wkey(wad), f.ph))
            located.append((f, wad, slot))
        # Data entries share (a winter map's scenery under two map skins) is
        # written once when the package replaces every one of them with the
        # same bytes: that is what it asks for
        blocked -= self._shared_by_all(located, targets, blocked)
        located = self._in_the_games_format(located)
        # A file the same as the game's own at its path: nothing to write
        same = self._same_as_own(located)
        if same:
            located = [item for item in located if (self._wkey(item[1]), item[0].ph) not in same]
            log.debug(f"[WADALIGN] {self.label}: {len(same)} file(s) are the game's own: not written")
        self.side = 0 if champions else 1
        if other_maps:
            log.debug(f"[WADALIGN] {self.label}: {other_maps} file(s) are for other maps than this game's: not placed")
        if not located and not new:
            if self.map_rebuilt:
                log.info(f"[WADALIGN] Placed {self.label}: its edits of the map's BIN")
                return
            if other_maps:
                log.info(f"[WADALIGN] Placed {self.label}: nothing of it is for map {self.b.map_id}")
                return
            raise ValueError("none of its files can be placed in this game")

        bins = [(f, wad, slot) for f, wad, slot in located if f.data[:4] == b"PROP"]
        others = [(f, wad, slot) for f, wad, slot in located if f.data[:4] != b"PROP"]

        # The paths every BIN involved names: the mod's own BINs and the game's
        redirects: Dict[int, str] = {}  # path hash -> the path to load instead
        mod_names: Dict[int, str] = {}
        mod_bins = [f.data for f, _, _ in bins] + [f.data for f in new if f.data[:4] == b"PROP"]
        for data in mod_bins:
            self.b.check()
            mod_names.update(prop_strings(data, self.b.check))
        # Files the mod's BINs name that neither the mod nor the WADs it goes in
        # have, but another game WAD has (a particle another champion ships):
        # brought along, as files new to these WADs
        new += self._borrowed_from_game(mod_names, files, targets)

        # A file at a new path that is a copy of a game file (mods move the game's
        # files they use under their own folder): the BINs naming it are pointed
        # at the game's own copy, and it takes no slot
        follow: Dict[int, int] = {}  # its path hash -> the game copy's
        copy_wads = self._copy_wads(targets, champions)
        mine = {(self._wkey(wad), f.ph) for f, wad, _slot in located}
        copies = self._game_copies(new, copy_wads, mine)
        for f in list(new):
            if f.ph not in copies:
                continue
            wad, game_ph = copies[f.ph]
            name = self._game_name(wad, game_ph)
            if name is None:
                if f.ph in mod_names:  # named by text: only the copy's own path would do
                    continue
                name = f"#{game_ph:016x}.{_EXT_OF_MAGIC.get(f.data[:4], 'bin')}"
            self._reserve(wad, game_ph)
            redirects[f.ph] = name
            follow[f.ph] = game_ph
            new.remove(f)
        if follow:
            log.info(f"[WADALIGN] {self.label}: {len(follow)} of its files are copies of the game's: "
                     "pointed at the game's own")

        # A TEX is written as a DDS (tex_as_dds): every one that does not fill
        # its slot exactly is padded, which the game misreads. One that fills
        # its own slot exactly stays as it is (a DDS, with its longer header,
        # would not fit there); it becomes a DDS if it has to be hosted
        new = [_as_dds(f) for f in new]
        others = [(f if _fills_its_slot(f, slot) else _as_dds(f), wad, slot) for f, wad, slot in others]

        # The slots of the files the skins it replaces named and no longer do
        # (their base mesh, textures and sounds): this package may borrow them
        freed, self._lent_banks = self._freed_slots(
            {f.ph: f.data for f in new + [item[0] for item in located]}, follow, champions)
        if freed:
            self._pool = self.b.host_pool().with_slots(freed)
            log.info(f"[WADALIGN] {self.label}: {len(freed)} slot(s) its skins no longer use "
                     f"({sum(r[2]['usz'] for r in freed) / 1e6:.1f} MB) take its files first")

        # Files a BIN names by hash (a file value: the XXH64 of the path) and not by text
        unnamed = {f.ph: f for f in new + [item[0] for item in others] if f.ph not in mod_names}
        unnamed_hashes = wanted_hashes(unnamed)
        for data in mod_bins:
            for _at, h in hash_offsets(data, unnamed_hashes):
                mod_names[h] = f"#{h:016x}.{_EXT_OF_MAGIC.get(unnamed[h].data[:4], 'bin')}"

        def names_of(wad: str, ph: int) -> List[Tuple[str, int, str]]:
            """(WAD, BIN path hash, string) of the game BINs naming *ph*: those of
            *wad*, and of its language's base WAD (Map11 for Map11.fr_FR)."""
            refs = [(wad, b_ph, s) for b_ph, s in bin_index(wad, self.b._slots(wad)[0], self.b.check).get(ph, [])]
            base = self.b.base_wad(wad)
            if base and base != wad:
                refs += [(base, b_ph, s) for b_ph, s in bin_index(base, self.b._slots(base)[0], self.b.check).get(ph, [])]
            return refs

        # Other files: same bytes are written once
        groups: Dict[bytes, List[Tuple[ModFile, str, dict]]] = {}
        for item in others:
            groups.setdefault(hashlib.sha256(item[0].data).digest(), []).append(item)
        game_refs: Set[Tuple[str, int]] = set()  # (WAD, BIN path hash) of game BINs naming moved files
        to_host: List[Tuple[bytes, list]] = []  # (bytes, the files of them something names) no own slot holds
        written_at: Dict[Tuple[str, int], bytes] = {}  # (WAD, data offset) -> the bytes written there
        unplaced: List[Tuple[ModFile, str]] = []  # files nothing names whose own slot does not take them
        # Replaced files whose bytes the game already has at another path (a
        # font mod that puts the game's own Chinese font in place of others):
        # what names them is pointed there, and nothing is written
        replaced_copies = self._game_copies([g[0][0] for g in groups.values()], copy_wads, mine)
        lendable = self._lendable()
        for group in groups.values():
            self.b.check()
            data = group[0][0].data
            named = []  # (its path, item) for the members something names
            for item in group:
                f, wad, _ = item
                refs = names_of(wad, f.ph)
                name = (refs[0][2] if refs else None) or mod_names.get(f.ph)
                named.append((name, item, refs))
            def in_place(f: ModFile, wad: str, slot: dict, thorough: bool = False,
                         payload: Optional[bytes] = None) -> bool:
                data_here = data if payload is None else payload
                if (self._wkey(wad), f.ph) in blocked:
                    # Stored uncompressed (a voice pack, an audio bank), and no
                    # other entry shares its data: written as it is, when its
                    # kind allows it (_made)
                    if slot["type"] != 0 or slot["dup"] or slot["off"] in targets[wad][1]:
                        return False
                    if not self._take(wad, f.ph):
                        return False
                    try:
                        self._write(wad, slot, data_here, f"mod|file|{f.ph}")
                        return True
                    except ValueError:
                        self.used_slots.discard((self._wkey(wad), f.ph))
                        return False
                at = (self._wkey(wad), slot["off"])
                if written_at.get(at) == data_here:
                    # Data it shares with another entry, written already
                    return self._take(wad, f.ph)
                if self._fits(slot, data_here) and self._take(wad, f.ph):
                    try:
                        self._write(wad, slot, data_here, f"mod|file|{f.ph}", thorough=thorough)
                        written_at[at] = data_here
                        return True
                    except ValueError:  # its compressed bytes do not fit
                        self.used_slots.discard((self._wkey(wad), f.ph))
                return False

            # A file nothing names stays at its own path, or is left out: nothing
            # could be pointed elsewhere
            for name, (f, wad, slot), _refs in named:
                # Its own slot is its only place: the slow levels too, before it is left out
                if not name and not in_place(f, wad, slot) and not in_place(f, wad, slot, thorough=True):
                    smaller = next((t for t in smaller_textures(data) if in_place(f, wad, slot, payload=t[0])), None)
                    if smaller is not None:
                        log.info(f"[WADALIGN] {self.label}: texture {f.ph:#018x} too big for its slot: "
                                 f"written at {smaller[1]}x{smaller[2]} (at a lower resolution)")
                        continue
                    unplaced.append((f, wad))
            moved = [row for row in named if row[0]]
            if not moved:
                continue
            copy = replaced_copies.get(group[0][0].ph)
            copy_name = self._game_name(*copy) if copy is not None else None
            if copy_name is not None and (self._wkey(copy[0]), copy[1]) not in self.used_slots:
                self._reserve(*copy)
                for _name, (f, _wad, _slot), refs in moved:
                    redirects[f.ph] = copy_name
                    game_refs.update((ref_wad, bin_ph) for ref_wad, bin_ph, _s in refs)
                log.info(f"[WADALIGN] {self.label}: {len(moved)} of its files are the game's {copy_name}: "
                         "pointed there")
                continue
            # The others: their bytes go once, into the smallest of their own slots
            # that holds them (aligning costs time in proportion to the slot's
            # size), else into a borrowed slot; every other one is then pointed
            # there. A slot packages may borrow comes last: it may be the only
            # one big enough for a file that has no slot of its own
            home = None
            for name, (f, wad, slot), _refs in sorted(
                    moved, key=lambda r: ((self._wkey(r[1][1]), r[1][0].ph) in lendable,
                                          r[1][2]["csz"], len(r[0]))):
                if in_place(f, wad, slot):
                    home = (name, f.ph)
                    break
            if home is None:
                # No slot of its own holds it: it is hosted with the new files,
                # in the order that gives the scarce big slots to what needs them
                # (a TEX as a DDS: a host slot is not its size)
                to_host.append(((tex_as_dds(data) or data) if data[:4] == b"TEX\x00" else data, moved))
                continue
            for name, (f, wad, slot), refs in moved:
                if f.ph != home[1]:
                    redirects[f.ph] = home[0]
                    game_refs.update((ref_wad, bin_ph) for ref_wad, bin_ph, _s in refs)

        self._report_unplaced(unplaced)

        # Files at paths the game does not have (a custom skin's own meshes and
        # textures): hosted, and the BINs naming them pointed there. Those of
        # the same bytes go once; a file nothing names is left out
        new_groups: Dict[bytes, List[ModFile]] = {}
        for f in new:
            new_groups.setdefault(hashlib.sha256(f.data).digest(), []).append(f)
        new_bins = [g for g in new_groups.values() if g[0].data[:4] == b"PROP"]
        self._measure([g[0].data for g in new_groups.values() if g[0].data[:4] != b"PROP"
                       and any(mod_names.get(f.ph) for f in g)])
        unnamed = 0
        # Every file to host, the new ones and those no own slot holds, in the
        # order of _host_order: the few big slots go to what the model shows
        hosting: List[Tuple[bytes, Optional[List[ModFile]], Optional[list]]] = (
            [(g[0].data, g, None) for g in new_groups.values() if g[0].data[:4] != b"PROP"]
            + [(data, None, moved) for data, moved in to_host])
        for data, group, moved in sorted(hosting, key=lambda h: _host_order(h[0])):
            self.b.check()
            if moved is not None:
                host = self._host_file(data, "mod|file", moved[0][0], None)
                if host is None:
                    host = self._host_smaller(data, "mod|file", moved[0][0], None)
                if host is None:
                    log.warning(f"[WADALIGN] {self.label}: left out {moved[0][0]} and {len(moved) - 1} more "
                                f"({len(data):,} B): no slot holds them" if len(moved) > 1 else
                                f"[WADALIGN] {self.label}: left out {moved[0][0]} ({len(data):,} B): no slot holds it")
                    continue
                for _name, (f, _wad, _slot), refs in moved:
                    redirects[f.ph] = host
                    game_refs.update((ref_wad, bin_ph) for ref_wad, bin_ph, _s in refs)
                continue
            names = [mod_names.get(f.ph) for f in group]
            named = [n for n in names if n]
            if not named:
                unnamed += len(group)
                continue
            host = self._host_file(data, "mod|new", named[0], named[0].rsplit(".", 1)[-1].lower())
            if host is None:
                host = self._host_smaller(data, "mod|new", named[0], named[0].rsplit(".", 1)[-1].lower())
            if host is None:
                log.warning(f"[WADALIGN] {self.label}: left out {named[0]} ({len(data):,} B): no slot holds it")
                continue
            for f, name in zip(group, names):
                if name:
                    redirects[f.ph] = host
        for group in new_bins:
            self.b.check()
            names = [mod_names.get(f.ph) for f in group]
            named = [n for n in names if n]
            if not named:
                unnamed += len(group)
                continue
            data = self._repointed(group[0].data, redirects)
            host = self._host_file(data, "mod|new", named[0], named[0].rsplit(".", 1)[-1].lower())
            if host is None:
                log.warning(f"[WADALIGN] {self.label}: left out {named[0]} ({len(data):,} B): no slot holds it")
                continue
            for f, name in zip(group, names):
                if name:
                    redirects[f.ph] = host
        if unnamed:
            log.debug(f"[WADALIGN] {self.label}: left out {unnamed} new file(s) nothing names")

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
                if self._is_map_bin(wad, bin_ph) and self.map_bin is not None:
                    original = self.map_bin[3]
                else:
                    with open(wad, "rb") as fh:
                        fh.seek(slot["off"])
                        original = decompress(fh.read(slot["csz"]))
                data = self._repointed(original, redirects)
                if data == original:
                    continue
                if self._is_map_bin(wad, bin_ph):
                    self._set_map_bin(wad, bin_ph, data)
                else:
                    self._place_bin(wad, bin_ph, slot, data)
                replaced.add((self._wkey(wad), bin_ph))
        self.finish()
        if not self.chunks and not self.map_rebuilt:
            from .build import _wkey

            own = {(_wkey(wad), f.ph) for f, wad, _slot in located}
            if own and not new and own <= self.held_by_others:
                # The skin a custom skin is put on, when the custom skin has
                # all its files: what it would show, the custom skin shows
                raise ValueError("the packages placed before it change all of its files")
            raise ValueError("none of its files could be placed")
        log.info(f"[WADALIGN] Placed {self.label}: {len(self.chunks)} slot(s), {len(redirects)} file(s) moved")

    def _shared_by_all(self, located: List[Tuple[ModFile, str, dict]], targets: Dict[str, Tuple[dict, Set[int]]],
                       blocked: Set[Tuple[str, int]]) -> Set[Tuple[str, int]]:
        """Of the *blocked* files whose own slot holds data other entries share,
        those whose sharers this package all replaces with the same bytes:
        writing the data once gives each what the package asks for."""
        mine = {(self._wkey(wad), f.ph): f.data for f, wad, _slot in located}
        sharers: Dict[Tuple[str, int], List[int]] = {}
        free: Set[Tuple[str, int]] = set()
        for f, wad, slot in located:
            key = (self._wkey(wad), f.ph)
            if key not in blocked or slot["type"] != 3:
                continue
            toc, shared = targets[wad]
            if slot["off"] not in shared:
                continue
            at = (self._wkey(wad), slot["off"])
            if at not in sharers:
                sharers[at] = [ph for ph, e in toc.items() if e["off"] == slot["off"]]
            if all(mine.get((at[0], ph)) == f.data for ph in sharers[at]):
                free.add(key)
        return free

    def _in_the_games_format(self, located: List[Tuple[ModFile, str, dict]]) -> List[Tuple[ModFile, str, dict]]:
        """*located* with each texture a mod stores uncompressed written as
        the game stores its own at that path (textures.py): DXT5, the same
        image a quarter of the size, which fills its own slot exactly. Only
        one too big for its slot, where the game's own is DXT5 of the same
        width and height without mipmaps."""
        out, converted = [], 0
        for f, wad, slot in located:
            info = tex_info(f.data) if len(f.data) > slot["usz"] and slot["type"] == 3 else None
            if info is not None and info[2] == TEX_BGRA8 and not info[3]:
                self.b.check()
                try:
                    with open(wad, "rb") as fh:
                        fh.seek(slot["off"])
                        own = _starts_with(fh.read(slot["csz"]), TEX_HEADER)
                except OSError:
                    own = b""
                game = tex_info(own)
                if game is not None and game == (info[0], info[1], TEX_DXT5, False):
                    smaller = bgra_tex_as_dxt5(f.data, own)
                    if smaller is not None and len(smaller) == slot["usz"]:
                        f = ModFile(f.wad, f.ph, smaller)
                        converted += 1
            out.append((f, wad, slot))
        if converted:
            log.info(f"[WADALIGN] {self.label}: {converted} texture(s) stored uncompressed are written in the "
                     "game's own format (DXT5): they take their own slots")
        return out

    @staticmethod
    def _wkey(path: str) -> str:
        from .build import _wkey

        return _wkey(path)

    @staticmethod
    def _repointed(data: bytes, redirects: Dict[int, str]) -> bytes:
        """A BIN with its references to moved files pointed at where they are
        now: path strings (any case), file hashes (XXH64 of the path) and
        links. Only the objects holding one are rewritten."""
        if not redirects or data[:4] != b"PROP":
            return data
        pb = PropBin.parse(data)
        found = path_strings(data)
        file_values = hash_offsets(data, set(redirects))
        # What this BIN names of the moved files is all its result depends on:
        # the same BIN with the same moves (the next map, the same mod placed
        # around other mods) is not rewritten again
        moved = {path_hash(text) for _at, text in found} | {h for _at, h in file_values}
        moved.update(path_hash(d.decode("latin1")) for d in pb.dependencies)
        moves = tuple(sorted((h, redirects[h]) for h in moved if h in redirects))
        if not moves:
            return data
        memo_key = (xxhash.xxh3_128_digest(data), moves)
        kept = _repointed_get(memo_key)
        if kept is not None:
            return kept
        out = ModPlacer._repoint(data, pb, found, file_values, redirects)
        _repointed_put(memo_key, out)
        return out

    @staticmethod
    def _repoint(data: bytes, pb: PropBin, found, file_values, redirects: Dict[int, str]) -> bytes:
        # Where each object's bytes are in the BIN
        starts, pos = [], data.find(pb.objects[0]) if pb.objects else 0
        for blob in pb.objects:
            pos = data.find(blob, pos)
            starts.append(pos)
            pos += len(blob)
        # The objects to rewrite, and where in each its values to replace are
        hit: Dict[int, List[int]] = {}
        strings: Dict[bytes, bytes] = {}
        for at, text in found:
            h = path_hash(text)
            if h in redirects and not redirects[h].startswith("#"):
                strings[text.lower().encode("latin1")] = redirects[h].encode("latin1")
                i = bisect.bisect_right(starts, at) - 1
                hit.setdefault(i, []).append(at - 2 - starts[i])
        files: Dict[int, int] = {}
        for at, h in file_values:
            files[h] = _target_hash(redirects[h])
            i = bisect.bisect_right(starts, at) - 1
            hit.setdefault(i, []).append(at - starts[i])
        changed = False
        deps = []
        for d in pb.dependencies:
            new = strings.get(d.lower())
            if new is None:
                h = path_hash(d.decode("latin1"))
                new = redirects[h].encode("latin1") if h in redirects else None
            deps.append(new if new else d)
            changed |= new is not None
        pb.dependencies = deps
        str_text = {k.decode("latin1"): v.decode("latin1") for k, v in strings.items()}
        for i in sorted(i for i in hit if i >= 0):
            blob = pb.objects[i]
            out = rewrite_paths(blob, strings, files, sorted(hit[i]))
            if out is None:  # 8-byte hashes: the full reading
                obj = decode_object(pb.classes[i], blob)
                if any([_repoint_value(f.value, str_text, files) for f in obj.fields]):
                    out = encode_object(obj)
            if out is not None and out != blob:
                pb.objects[i] = out
                changed = True
        return pb.to_bytes() if changed else data
