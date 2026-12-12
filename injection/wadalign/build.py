#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Make skin packages into a patch of the game's WADs (WadAlign's apply_fantome.py).

A package is a .fantome holding the champion's WAD with the skin as skin 0
(data/characters/<champion>/skins/skin0.bin) and the files it changes: BINs,
meshes (.skn) and Wwise banks. Textures and models of a real skin are already
in the game's WAD; skin0.bin is what points the champion at them. Nothing in
an archive's table of contents changes, so each file goes into an existing
zstd slot, aligned to that slot's size and checksum:

- skin0.bin is too big for the champion's own skin0 slot once rewritten, so it
  goes into unused slots of Global.wad.client (GLOBAL_BORROW_SLOTS), and the
  champion's skin0 slot gets a small BIN linking to them;
- an extra BIN (the animations BIN) goes into a Global slot too;
- a mesh goes back into its own slot, trimmed to fit when it has to;
- an events bank goes into its own slot, or an _events.bnk slot of the
  champion's WAD the skin does not use, or one of the map's MAP_EVENTS_DONORS;
- a shared bank (Common.wad.client's) goes into its own slot or one of the
  map's SHARED_BANK_DONORS, and the map's BIN is pointed at it.

The slot choices, the zstd levels and the filler follow apply_fantome.py, so a
package built alone gives its bytes exactly. Several packages (the player's
skin and friends' skins) share one patch: a package that cannot be placed is
left out and the others are kept.

The game's WADs must hold the game's own bytes when a patch is built: the
patch reads them as its source (see patch.py, which restores them first).
"""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FrameNotReady
import os
import re
import struct
import threading
import zipfile
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from utils.core.logging import get_logger

from .propbin import PropBin, PropError, dummy_entry_cost
from .wad import (
    content_digest,
    HEADER_SIZE,
    ENTRY_SIZE,
    SKIP_MAGIC,
    cached_toc,
    decompress,
    decompress_subchunks,
    det_filler,
    holds_patch,
    make_frame,
    path_hash,
    prefix_budget,
    read_head_and_toc,
    subchunk_meta,
    wad_toc_data,
    xx3,
)
from .xxh3_align import choose_construction, solve_xxh3_64_at_block, solve_xxh3_64_suffix

log = get_logger()

# Unused TFT / Loot zstd slots in Global.wad.client with known plaintext paths.
GLOBAL_BORROW_SLOTS = [
    "ASSETS/UX/TFT/Mograph/Playbooks/Champions/Legend_FullScreen_AurelionSol_2048.tex",
    "ASSETS/UX/TFT/Mograph/Playbooks/Champions/Legend_FullScreen_TwistedFate_2048.tex",
    "ASSETS/UX/TFT/Mograph/Playbooks/Champions/Legend_FullScreen_TahmKench_2048.tex",
    "ASSETS/UX/TFT/Mograph/Playbooks/Champions/Legend_FullScreen_LeeSin_2048.tex",
    "ASSETS/UX/TFT/Mograph/Playbooks/Champions/Legend_FullScreen_Caitlyn_2048.tex",
    "ASSETS/Maps/Particles/TFT/Booms/UnboundLeblanc_Coven/PetStyleTwoLeblanc_Coven_Boom_AlterEgo.skn",
    "ASSETS/Maps/Particles/TFT/Booms/Chibi_Leesin_DragonFist/PetChibiLeeSin_DragonFist_Boom_ANM2.skn",
    "ASSETS/Maps/Particles/TFT/Zooms/Portal2_Worlds2025/TFT_Portal2_Worlds2025_Yunara_Ani_ZoomArrive.skn",
    "ASSETS/Loot/Companions/Ghosty/Loot_Ghosty_Sentinel_Sentinel1_Tier1.tex",
    "ASSETS/Loot/Companions/Buglet/Loot_Buglet_Sentinel_Sentinel1_Tier1.tex",
    "ASSETS/Loot/Companions/Gargoyle/Loot_Gargoyle_Sentinel_Sentinel1_Tier1.tex",
    "ASSETS/Loot/Companions/SGPig/Loot_SGPig_Lovestruck_Tier3.tex",
    "ASSETS/Loot/Companions/SGPig/Loot_SGPig_Firecracker_Tier3.tex",
    "ASSETS/Loot/Companions/SGPig/Loot_SGPig_Fuwa_Tier3.tex",
]

# Per map, _events.bnk slots of its WAD that a normal game there does not
# play (other game modes', a ward skin's and past events' banks, chosen by name),
# lent to the skin's events banks no slot of the champion's own WAD can hold.
# Relative to DATA/FINAL. Other maps lend nothing.
MAP_EVENTS_DONORS = {
    11: [  # Summoner's Rift
        ("Maps/Shipping/Map11.wad.client", "assets/sounds/wwise2016/sfx/shared/mode_ruby_global_sfx_events.bnk"),
        ("Maps/Shipping/Map11.wad.client", "assets/sounds/wwise2016/sfx/shared/items_sightward_skin09_events.bnk"),
        ("Maps/Shipping/Map11.wad.client", "assets/sounds/wwise2016/sfx/shared/env_map11_bloom2025_events.bnk"),
    ],
    12: [  # Howling Abyss (ARAM); mode_kiwi (ARAM: Mayhem) and the crepe banks are left alone
        ("Maps/Shipping/Map12.wad.client", "assets/sounds/wwise2016/sfx/shared/mode_jade_sfx_events.bnk"),
        ("Maps/Shipping/Map12.wad.client", "assets/sounds/wwise2016/sfx/shared/mode_slime2018_sfx_events.bnk"),
        ("Maps/Shipping/Map12.wad.client", "assets/sounds/wwise2016/sfx/shared/items_sightward_skin09_events.bnk"),
        ("Maps/Shipping/Map12.wad.client", "assets/sounds/wwise2016/sfx/shared/env_map11_bloom2025_events.bnk"),
        ("Maps/Shipping/Map12.wad.client", "assets/sounds/wwise2016/sfx/shared/env_map14_sfx_events.bnk"),
    ],
}

# Per map, unused _events.bnk slots for the package's shared banks (those of
# Common.wad.client, such as the killstreak bank). A shared bank is named by
# BankUnits of common.bin and of the map's own BIN; common.bin cannot be
# rewritten (Riot's zstd frame leaves no room in its slot), so only the map BIN
# points at the lent slot, and a lent path must be exactly as long as the
# bank's own: swapping it then changes no size in the map BIN. {locale} is the
# game's locale.
SHARED_BANK_DONORS = {
    11: [("Maps/Shipping/Map11.wad.client",
          "assets/sounds/wwise2016/sfx/shared/mus_map11_seasonal_25s1_boba_events.bnk")],
    12: [("Maps/Shipping/Map12.{locale}.wad.client",
          "assets/sounds/wwise2016/vo/en_us/shared/npc_map12_bilgewater_vo_events.bnk")],
}

VO_LOCALES = ("fr_FR", "de_DE", "es_ES", "it_IT", "ko_KR", "ja_JP", "zh_CN", "pt_BR", "ru_RU", "pl_PL", "tr_TR")

SKN_MAGIC = b"\x33\x22\x11\x00"

# Aligned chunks are cached by everything they depend on (the payload's bytes, the slot's size and
# checksum, the key that seeds the filler, the lowest zstd level): a build whose inputs did not
# change reuses them instead of compressing again. A cached chunk is checked like a new one.
# Same format and keys as WadAlign's data/cache/chunks.
CHUNK_CACHE_VERSION = b"1"


class PackageError(ValueError):
    """A package that cannot be placed in the game's WADs."""


class NotASkin(PackageError):
    """A package holding no champion's skin0.bin: a custom mod (see mods.py)."""


class BuildCancelled(Exception):
    """The build was called off (the injection at the threshold needs the files now)."""


class GameFilesPatched(ValueError):
    """A game WAD still holds a patch nothing knows how to take out (its record
    was lost): building on it would save the patch's bytes as the game's."""


# ------------------------------------------------------------ payload makers

def pad_prop_exact(raw_bin: bytes, target_size: int, dummy_index: int = 100) -> bytes:
    """Pad a PROP v3 binary to exact target_size with valid dummy PROP objects.

    The dummies' paths start at *dummy_index*: BINs loaded together (a stub
    and the parts it links) take different ranges, so no two share an object.
    """
    if len(raw_bin) == target_size:
        return raw_bin
    if len(raw_bin) > target_size:
        raise ValueError(f"PROP bin ({len(raw_bin):,} B) exceeds slot usz ({target_size:,} B)")
    pb = PropBin.parse(raw_bin)
    need = target_size - len(pb.to_bytes())
    overhead = dummy_entry_cost(0)
    if need < overhead:
        raise ValueError(f"PROP bin needs {need} B pad (min dummy is {overhead} B)")
    max_str = 65500
    max_per = overhead + max_str
    k = (need + max_per - 1) // max_per
    rem = need - overhead * k
    for i in range(k):
        slen = min(max_str, rem)
        rem -= slen
        pb.append_dummy(slen, path_index=dummy_index + i)
    out = pb.to_bytes()
    if len(out) != target_size:
        raise AssertionError(f"padded PROP is {len(out):,} B, expected {target_size:,} B")
    PropBin.parse(out)
    return out


def split_prop(raw_bin: bytes, parts: int) -> List[bytes]:
    """`raw_bin` as `parts` PROP files holding its objects in order, balanced by size.

    The first part keeps the dependencies; a stub linking the parts in order
    loads the same objects in the same order (a linked file's own dependencies
    load before its objects).
    """
    if parts == 1:
        return [raw_bin]
    pb = PropBin.parse(raw_bin)
    if pb.object_count < parts:
        raise ValueError(f"{pb.object_count} objects cannot make {parts} parts")
    sizes = [len(o) + 8 for o in pb.objects]
    total = sum(sizes)
    cuts, run, k = [0], 0, 1
    for i, s in enumerate(sizes):
        if k < parts and run >= total * k / parts and i > cuts[-1]:
            cuts.append(i)
            k += 1
        run += s
    while len(cuts) < parts:  # very uneven objects: cut at the last ones
        cuts.append(max(cuts[-1] + 1, pb.object_count - (parts - len(cuts))))
    cuts.append(pb.object_count)
    out = []
    for n, (a, b) in enumerate(zip(cuts, cuts[1:])):
        part = PropBin(pb.version, pb.dependencies if n == 0 else [], pb.classes[a:b], pb.objects[a:b])
        out.append(part.to_bytes())
    merged = PropBin.parse(out[0])
    for extra in out[1:]:
        p = PropBin.parse(extra)
        merged.classes += p.classes
        merged.objects += p.objects
    if merged.to_bytes() != raw_bin:
        raise AssertionError("split parts do not add back up to the BIN")
    return out


def pad_bnk_exact(raw_bnk: bytes, target_size: int) -> bytes:
    """Pad a Wwise .bnk to exact target_size by extending the BKHD chunk with zero bytes.

    Wwise's ProcessBankHeader skips any extra bytes inside BKHD (its native alignment
    mechanism), whereas unknown trailing FourCC chunks like JUNK are rejected.
    """
    need = target_size - len(raw_bnk)
    if need == 0:
        return raw_bnk
    if need < 0:
        raise ValueError(f"BNK ({len(raw_bnk):,} B) exceeds slot usz ({target_size:,} B)")
    if raw_bnk[:4] != b"BKHD" or len(raw_bnk) < 8:
        raise ValueError("invalid Wwise .bnk header (expected BKHD)")
    bkhd_size = struct.unpack_from("<I", raw_bnk, 4)[0]
    bkhd_end = 8 + bkhd_size
    if bkhd_end > len(raw_bnk):
        raise ValueError(f"truncated BKHD chunk ({bkhd_end} > {len(raw_bnk)})")
    return (
        b"BKHD"
        + struct.pack("<I", bkhd_size + need)
        + raw_bnk[8:bkhd_end]
        + b"\x00" * need
        + raw_bnk[bkhd_end:]
    )


def trim_skn_to_fit(skn: bytes, target_usz: int) -> bytes:
    """Trim the last geometry submesh of an SKN v4.x so added zero-geometry markers fit target_usz."""
    if len(skn) <= target_usz:
        return skn + b"\x00" * (target_usz - len(skn))
    magic, major, minor = struct.unpack_from("<IHH", skn, 0)
    if magic != 0x00112233 or major < 4:
        raise ValueError(f"unsupported SKN version {major}.{minor} ({magic:#x})")
    nsub = struct.unpack_from("<I", skn, 8)[0]
    subs = []
    pos = 12
    for _ in range(nsub):
        name = skn[pos:pos + 64]
        sv, nv, si, ni = struct.unpack_from("<4I", skn, pos + 64)
        subs.append([name, sv, nv, si, ni])
        pos += 80
    flags, nidx, nvert, vtx_size, vtx_type = struct.unpack_from("<5I", skn, pos)
    bbox = skn[pos + 20:pos + 60]  # 40 bytes (bounding box + sphere)
    data_off = pos + 60
    idx_bytes = nidx * 2
    vtx_bytes = nvert * vtx_size
    if data_off + idx_bytes + vtx_bytes > len(skn):
        raise ValueError("SKN buffer layout mismatch")
    tail = skn[data_off + idx_bytes + vtx_bytes:]

    # Find the last submesh that actually has geometry at the end of the vertex/index buffers
    last_geo = next((i for i in range(nsub - 1, -1, -1) if subs[i][2] > 0), None)
    if last_geo is None:
        raise ValueError("SKN has no geometry submesh to trim")
    _, sv, nv, si, ni = subs[last_geo]
    if sv + nv != nvert or si + ni != nidx:
        raise ValueError(f"last geometry submesh {last_geo} is not at buffer end")

    # Zero out that last geometry submesh so all earlier submeshes and all
    # marker submeshes stay untouched with valid indices.
    subs[last_geo][1] = 0
    subs[last_geo][2] = 0
    subs[last_geo][3] = 0
    subs[last_geo][4] = 0
    new_nidx = si
    new_nvert = sv

    out = bytearray()
    out += struct.pack("<IHHI", magic, major, minor, nsub)
    for name, s_v, n_v, s_i, n_i in subs:
        out += name + struct.pack("<4I", s_v, n_v, s_i, n_i)
    out += struct.pack("<5I", flags, new_nidx, new_nvert, vtx_size, vtx_type)
    out += bbox
    out += skn[data_off:data_off + new_nidx * 2]
    out += skn[data_off + idx_bytes:data_off + idx_bytes + new_nvert * vtx_size]
    out += tail

    if len(out) > target_usz:
        raise ValueError(f"SKN still {len(out):,} B after trimming submesh {last_geo} (target {target_usz:,} B)")
    out += b"\x00" * (target_usz - len(out))
    return bytes(out)


def replace_prop_string_values(raw_bin: bytes, replacements: Dict[str, str]) -> bytes:
    """Replace exact string values (case-insensitive) inside PROP dependencies and string fields."""
    pb = PropBin.parse(raw_bin)
    low_map = {k.lower(): v for k, v in replacements.items()}

    # 1. Replace dependencies
    new_deps = []
    for d in pb.dependencies:
        ds = d.decode("latin1")
        new_deps.append(low_map.get(ds.lower(), ds).encode("latin1"))
    pb.dependencies = new_deps

    # 2. Replace length-prefixed UTF-8 strings inside object blobs that contain any target key
    key_bytes = [k.encode("latin1") for k in low_map]
    for idx, blob in enumerate(pb.objects):
        low_blob = blob.lower()
        if any(kb in low_blob for kb in key_bytes):
            pb.objects[idx] = _patch_blob_strings(blob, pb.classes[idx], low_map)

    out = pb.to_bytes()
    PropBin.parse(out)
    return out


def _patch_blob_strings(blob: bytes, cls_hash: int, low_map: Dict[str, str]) -> bytes:
    """Walk a PROP object blob and replace matching strings while updating all enclosing u32 sizes."""
    out = bytearray(blob[:6])
    prop_count = struct.unpack_from("<H", blob, 4)[0]
    pos = 6
    for _ in range(prop_count):
        nh_bytes = blob[pos:pos + 4]
        nh = struct.unpack_from("<I", blob, pos)[0]
        tid = blob[pos + 4]
        pos += 5
        eff_tid = 18 if (tid == 17 and cls_hash == 0xFF9D3409 and nh == 0x8D39BDE6) else tid
        val_bytes, pos = _patch_value(blob, pos, eff_tid, low_map)
        out += nh_bytes + bytes([tid]) + val_bytes
    if pos != len(blob):
        raise PropError(f"string walker ended at {pos}, expected {len(blob)}")
    return bytes(out)


_FIXED = {
    0: 0, 1: 1, 2: 1, 3: 1, 4: 2, 5: 2, 6: 4, 7: 4, 8: 8, 9: 8,
    10: 4, 11: 8, 12: 12, 13: 16, 14: 64, 15: 4, 17: 4, 18: 8,
    0x84: 4, 0x87: 1,
}


def _patch_value(blob: bytes, pos: int, tid: int, low_map: Dict[str, str]) -> Tuple[bytes, int]:
    if tid in _FIXED:
        n = _FIXED[tid]
        return blob[pos:pos + n], pos + n
    if tid == 0x10:  # string
        ln = struct.unpack_from("<H", blob, pos)[0]
        s = blob[pos + 2:pos + 2 + ln].decode("latin1")
        rep = low_map.get(s.lower())
        if rep is not None:
            rb = rep.encode("latin1")
            return struct.pack("<H", len(rb)) + rb, pos + 2 + ln
        return blob[pos:pos + 2 + ln], pos + 2 + ln
    if tid in (0x80, 0x81):  # list / list2
        elem_t = blob[pos]
        sz = struct.unpack_from("<I", blob, pos + 1)[0]
        cnt = struct.unpack_from("<I", blob, pos + 5)[0]
        end = pos + 5 + sz
        cur = pos + 9
        body = bytearray(struct.pack("<I", cnt))
        for _ in range(cnt):
            eb, cur = _patch_value(blob, cur, elem_t, low_map)
            body += eb
        if cur != end:
            raise PropError(f"list walk mismatch {cur} != {end}")
        return bytes([elem_t]) + struct.pack("<I", len(body)) + bytes(body), end
    if tid in (0x82, 0x83):  # pointer / embed
        cls = struct.unpack_from("<I", blob, pos)[0]
        if tid == 0x82 and cls == 0:
            return blob[pos:pos + 4], pos + 4
        sz = struct.unpack_from("<I", blob, pos + 4)[0]
        fcnt = struct.unpack_from("<H", blob, pos + 8)[0]
        end = pos + 8 + sz
        cur = pos + 10
        body = bytearray(struct.pack("<H", fcnt))
        for _ in range(fcnt):
            nh = blob[cur:cur + 4]
            ft = blob[cur + 4]
            cur += 5
            vb, cur = _patch_value(blob, cur, ft, low_map)
            body += nh + bytes([ft]) + vb
        if cur != end:
            raise PropError(f"struct walk mismatch {cur} != {end}")
        return struct.pack("<II", cls, len(body)) + bytes(body), end
    if tid == 0x85:  # option
        elem_t = blob[pos]
        present = blob[pos + 1]
        if not present:
            return blob[pos:pos + 2], pos + 2
        vb, end = _patch_value(blob, pos + 2, elem_t, low_map)
        return bytes([elem_t, present]) + vb, end
    if tid == 0x86:  # map
        kt, vt = blob[pos], blob[pos + 1]
        sz = struct.unpack_from("<I", blob, pos + 2)[0]
        cnt = struct.unpack_from("<I", blob, pos + 6)[0]
        end = pos + 6 + sz
        cur = pos + 10
        body = bytearray(struct.pack("<I", cnt))
        for _ in range(cnt):
            kb, cur = _patch_value(blob, cur, kt, low_map)
            vb, cur = _patch_value(blob, cur, vt, low_map)
            body += kb + vb
        if cur != end:
            raise PropError(f"map walk mismatch {cur} != {end}")
        return bytes([kt, vt]) + struct.pack("<I", len(body)) + bytes(body), end
    raise PropError(f"unsupported PROP type {tid:#x} at {pos}")


def wwise_hash(name: str) -> int:
    """Wwise 32-bit FNV-1 hash of lowercase bank stem."""
    h = 2166136261
    for b in name.lower().encode("ascii"):
        h = ((h * 16777619) ^ b) & 0xFFFFFFFF
    return h


def retarget_play_actions(bnk: bytearray, start: int, old_id: int, new_id: int) -> int:
    """Point the bank's Play actions that name `old_id` at `new_id`; return how many changed.

    Every Play action of a game bank names the bank holding it: its body ends
    [fade curve u8][bank id u32][u32 0], so the id is 8 bytes before the end.
    `start` is where the sections after BKHD begin.
    """
    old = struct.pack("<I", old_id)
    renamed = 0
    q = start
    while q + 8 <= len(bnk):
        size = struct.unpack_from("<I", bnk, q + 4)[0]
        if bytes(bnk[q:q + 4]) == b"HIRC":
            end = q + 8 + size
            p = q + 12
            for _ in range(struct.unpack_from("<I", bnk, q + 8)[0]):
                obj_type, body_size = bnk[p], struct.unpack_from("<I", bnk, p + 1)[0]
                body = p + 5
                if (obj_type == 3 and body_size >= 14 and bnk[body + 4:body + 6] == b"\x03\x04"
                        and bnk[body + body_size - 8:body + body_size - 4] == old):
                    struct.pack_into("<I", bnk, body + body_size - 8, new_id)
                    renamed += 1
                p = body + body_size
            if p != end:
                raise ValueError(f"HIRC objects end at {p}, chunk at {end}")
        q += 8 + size
    if q != len(bnk):
        raise ValueError(f"bank sections end at {q}, file at {len(bnk)}")
    return renamed


# ------------------------------------------------------------ aligned chunks

# Aligned chunks made in this session, kept in memory (a chunk only depends on
# its payload, its slot and its key): a build that comes back to the same file,
# such as the injection after the countdown prepared it, reuses them.
_MEMORY_CACHE: "OrderedDict[bytes, Tuple[Optional[bytes], int, str]]" = OrderedDict()
_MEMORY_CACHE_BYTES = 0
_MEMORY_CACHE_LIMIT = 256 * 1024 * 1024
_MEMORY_CACHE_LOCK = threading.Lock()


def _memory_key(payload: bytes, slot: dict, key: str, min_level: int, zero_filler: bool,
                max_level: int = 22, size_hint: Optional[int] = None) -> bytes:
    h = hashlib.sha256()
    for part in (key.encode(), f"{min_level}-{max_level}-{size_hint}".encode(), b"z" if zero_filler else b"d",
                 f"{slot['csz']}:{slot['usz']}:{slot['ck']:x}".encode(), hashlib.sha256(payload).digest()):
        h.update(len(part).to_bytes(4, "little") + part)
    return h.digest()


def _memory_get(k: bytes):
    with _MEMORY_CACHE_LOCK:
        hit = _MEMORY_CACHE.get(k)
        if hit is not None:
            _MEMORY_CACHE.move_to_end(k)
        return hit


def _memory_put(k: bytes, value: Tuple[Optional[bytes], int, str]) -> None:
    global _MEMORY_CACHE_BYTES
    with _MEMORY_CACHE_LOCK:
        if k in _MEMORY_CACHE:
            return
        _MEMORY_CACHE[k] = value
        _MEMORY_CACHE_BYTES += len(value[0] or b"")
        while _MEMORY_CACHE_BYTES > _MEMORY_CACHE_LIMIT and _MEMORY_CACHE:
            _old, (aligned, _lv, _text) = _MEMORY_CACHE.popitem(last=False)
            _MEMORY_CACHE_BYTES -= len(aligned or b"")


# Files from this size are compressed on a thread of their own (ChunkMaker._frame)
_FRAME_ASIDE = 256 * 1024
_FRAMES = ThreadPoolExecutor(max_workers=2, thread_name_prefix="WadAlignFrame")


class ChunkMaker:
    """Aligned zstd chunks, kept in memory for the session, and on disk too
    when given a folder (WadAlign's cache)."""

    def __init__(self, cache_dir: Optional[Path] = None):
        self.cache_dir = Path(cache_dir) if cache_dir else None
        # Called before each compression (a build's check: it raises when the
        # build is called off)
        self.check: Callable[[], None] = lambda: None

    def _frame(self, payload: bytes, level: int, size_hint: Optional[int]) -> bytes:
        """make_frame, called off with the build: compressing a file of
        several MB takes tenths of a second in one call, which a build told to
        stop (the injection waits for the game's files) cannot spend. It runs
        on another thread, and this one asks meanwhile (check)."""
        if len(payload) < _FRAME_ASIDE:
            return make_frame(payload, level, size_hint)
        frame = _FRAMES.submit(make_frame, payload, level, size_hint)
        while True:
            try:
                return frame.result(timeout=0.02)
            except FrameNotReady:
                self.check()  # raises when the build is called off: the frame is dropped

    def _cache_path(self, payload: bytes, slot: dict, key: str, min_level: int) -> Optional[Path]:
        if self.cache_dir is None:
            return None
        h = hashlib.sha256()
        for part in (CHUNK_CACHE_VERSION, key.encode(), str(min_level).encode(),
                     f"{slot['csz']}:{slot['ck']:x}".encode(), hashlib.sha256(payload).digest()):
            h.update(len(part).to_bytes(4, "little") + part)
        return self.cache_dir / (h.hexdigest() + ".chunk")

    def _cache_put(self, path: Path, ok: bool, lv: int, text: str, aligned: bytes = b"") -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            t = text.encode()
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(b"WAC1" + bytes([0 if ok else 1, lv]) + struct.pack("<H", len(t)) + t + aligned)
            os.replace(tmp, path)
        except OSError as e:  # the cache only saves time
            log.debug(f"[WADALIGN] Could not cache a chunk: {e}")

    def aligned(self, payload: bytes, slot: dict, key: str, min_level: int = 3,
                zero_filler: bool = False, max_level: int = 22,
                size_hint: Optional[int] = None) -> Tuple[bytes, int, str]:
        """*payload* as a chunk of exactly the slot's size and checksum.

        The bytes after the zstd frame are a filler only the checksum reads:
        WadAlign's (a SHA-256 stream of *key*, so a skin gives its exact bytes)
        or zeros (*zero_filler*: much faster for big slots). Compression levels
        from *min_level* to *max_level* are tried. Raises ValueError when the
        payload's compressed bytes do not fit the slot.
        """
        mkey = _memory_key(payload, slot, key, min_level, zero_filler, max_level, size_hint)
        hit = _memory_get(mkey)
        if hit is not None:
            aligned, lv, text = hit
            if aligned is None:
                raise ValueError(text)
            return aligned, lv, f"{text}, in memory"
        try:
            result = self._aligned(payload, slot, key, min_level, zero_filler, max_level, size_hint)
        except ValueError as e:
            _memory_put(mkey, (None, 0, str(e)))
            raise
        _memory_put(mkey, result)
        return result

    def _aligned(self, payload: bytes, slot: dict, key: str, min_level: int,
                 zero_filler: bool, max_level: int = 22,
                 size_hint: Optional[int] = None) -> Tuple[bytes, int, str]:
        cache_path = (self._cache_path(payload, slot, key, min_level)
                      if not zero_filler and max_level == 22 and size_hint is None else None)
        if cache_path is not None and cache_path.exists():
            try:
                blob = cache_path.read_bytes()
            except OSError:
                blob = b""
            if blob[:4] == b"WAC1":
                status, lv = blob[4], blob[5]
                n = struct.unpack_from("<H", blob, 6)[0]
                text = blob[8:8 + n].decode()
                if status == 1:
                    raise ValueError(text)  # this payload does not fit this slot
                aligned = blob[8 + n:]
                if len(aligned) == slot["csz"] and xx3(aligned) == slot["ck"] and decompress(aligned) == payload:
                    return aligned, lv, f"{text}, cached"

        budget = prefix_budget(slot["csz"])
        frame = None
        cand = b""
        used_lv = min_level
        # A mod's file (zero filler) tries a ladder of levels, a skin every level (WadAlign's bytes)
        levels = (sorted({min_level} | {lv for lv in (6, 9, 14, 19, 22) if min_level < lv <= max_level})
                  if zero_filler else range(min_level, max_level + 1))
        for lv in levels:
            self.check()
            cand = self._frame(payload, lv, size_hint)
            if len(cand) + 8 <= budget:
                frame, used_lv = cand, lv
                break
        if frame is None:
            msg = (f"{key}: compressed payload ({len(cand) + 8:,} B at lv{max_level}) "
                   f"exceeds slot budget {budget:,} B (csz {slot['csz']:,})")
            if cache_path is not None:
                self._cache_put(cache_path, False, 0, msg)
            raise ValueError(msg)
        prefix = frame + struct.pack("<II", SKIP_MAGIC, slot["csz"] - len(frame) - 8)
        mode = choose_construction(len(prefix), slot["csz"])
        if mode is None:
            raise ValueError(f"{key}: no closed-form window for csz {slot['csz']}")
        if zero_filler:
            aligned = solve_xxh3_64_suffix(prefix, slot["csz"], slot["ck"], zero_filler=True)
        else:
            need = slot["csz"] - len(prefix)
            aligned = solve_xxh3_64_suffix(prefix, slot["csz"], slot["ck"], filler=det_filler(key, need))
        if xx3(aligned) != slot["ck"]:
            raise AssertionError(f"{key}: aligned digest mismatch")
        if decompress(aligned) != payload:
            raise AssertionError(f"{key}: aligned chunk decompression mismatch")
        if cache_path is not None:
            self._cache_put(cache_path, True, used_lv, mode, aligned)
        return aligned, used_lv, mode

    def aligned_raw(self, data: bytes, slot: dict, key: str) -> bytes:
        """*data* as an uncompressed (type 0) slot's exact bytes: the file, zeros,
        and 32 bytes solved so the slot keeps its checksum (in its last 1 KiB
        block, after the file). Only for a file whose reader ignores what follows
        it (mods.raw_slot_takes). ValueError when the slot cannot take it."""
        size = slot["csz"]
        if slot["type"] != 0 or slot["usz"] != size:
            raise ValueError(f"{key}: not an uncompressed slot")
        if len(data) + 2048 > size:
            raise ValueError(f"{key}: {len(data):,} B leave no room in an uncompressed slot of {size:,} B")
        out = solve_xxh3_64_suffix(data, size, slot["ck"], zero_filler=True)
        if xx3(out) != slot["ck"] or out[:len(data)] != data:
            raise AssertionError(f"{key}: uncompressed slot alignment mismatch")
        return out

    def aligned_raw_bnk(self, raw_bnk: bytes, slot: dict, target_path: Optional[str], key: str) -> bytes:
        """A Wwise bank as an uncompressed (type 0) slot's exact bytes: the game
        stores its audio banks that way. The bank's header (BKHD) is padded to
        the slot's size, which Wwise skips, and the 32 bytes that keep the
        slot's checksum are solved inside that padding (bytes after the bank
        would be read as a section). In the slot named *target_path*, another
        name than its own, the bank is renamed as aligned_bnk does; None keeps
        its ID (its own slot). ValueError when the slot cannot take it."""
        size = slot["csz"]
        if slot["type"] != 0 or slot["usz"] != size:
            raise ValueError(f"{key}: not an uncompressed slot")
        bnk = bytearray(raw_bnk)
        if bnk[:4] != b"BKHD" or len(bnk) < 16:
            raise ValueError(f"{key}: invalid Wwise .bnk header")
        bkhd_end = 8 + struct.unpack_from("<I", bnk, 4)[0]
        if bkhd_end > len(bnk):
            raise ValueError(f"{key}: truncated BKHD chunk ({bkhd_end} > {len(bnk)})")
        if target_path is not None:
            new_id = wwise_hash(os.path.splitext(os.path.basename(target_path))[0])
            old_id = struct.unpack_from("<I", bnk, 12)[0]
            if new_id != old_id:
                struct.pack_into("<I", bnk, 12, new_id)
                retarget_play_actions(bnk, bkhd_end, old_id, new_id)
        # The padding is [bkhd_end, bkhd_end + need): the solved bytes take the
        # start of the first 1 KiB block wholly inside it
        need = size - len(bnk)
        block = -(-bkhd_end // 1024)
        if need < 0 or (block + 1) * 1024 > bkhd_end + need or block >= (size - 1) // 1024:
            raise ValueError(f"{key}: {len(bnk):,} B leave no room in an uncompressed slot of {size:,} B")
        padded = pad_bnk_exact(bytes(bnk), size)
        out = solve_xxh3_64_at_block(padded, slot["ck"], block)
        at = block * 1024
        if xx3(out) != slot["ck"] or out[:at] != padded[:at] or out[at + 128:] != padded[at + 128:]:
            raise AssertionError(f"{key}: uncompressed bank alignment mismatch")
        return out

    def aligned_bnk(self, raw_bnk: bytes, slot: dict, target_path: str, key: str) -> Tuple[bytes, int, str]:
        """Host a Wwise .bnk in the zstd .bnk slot named `target_path`.

        Events banks lent _audio.bnk slots loaded no event in game, even the
        game's own banks: an events bank goes in an _events.bnk slot. Under another
        name than its own, the bank is renamed as Wwise would have built it there:
        its ID, in BKHD and in each of its Play actions (which name their bank),
        becomes the hash of the new file stem, as every game bank's is. BKHD
        padding, which Wwise skips, brings it to the slot's size; the zstd frame
        and a skippable frame after it are aligned to the slot's checksum.
        """
        if slot["type"] != 3:
            raise ValueError(f"{key}: expected a zstd (type 3) slot")
        bnk = bytearray(raw_bnk)
        if bnk[:4] != b"BKHD" or len(bnk) < 16:
            raise ValueError(f"{key}: invalid Wwise .bnk header")
        bkhd_end = 8 + struct.unpack_from("<I", bnk, 4)[0]
        if bkhd_end > len(bnk):
            raise ValueError(f"{key}: truncated BKHD chunk ({bkhd_end} > {len(bnk)})")
        new_id = wwise_hash(os.path.splitext(os.path.basename(target_path))[0])
        old_id = struct.unpack_from("<I", bnk, 12)[0]
        renamed = 0
        if new_id != old_id:
            struct.pack_into("<I", bnk, 12, new_id)
            renamed = retarget_play_actions(bnk, bkhd_end, old_id, new_id)
        padded = pad_bnk_exact(bytes(bnk), slot["usz"])
        aligned, lv, mode = self.aligned(padded, slot, key)
        return aligned, lv, f"{mode}, {renamed} play actions renamed"


# ------------------------------------------------------------ the patch

@dataclass
class SlotPatch:
    off: int
    csz: int
    data: bytes
    orig_digest: str  # wad.content_digest of the game's own bytes
    new_digest: str  # and of the patch's
    # The game's own bytes, while a patch built ahead waits: PatchStore keeps
    # them (keep_originals) so the threshold has nothing to copy, then drops them
    orig: Optional[bytes] = None


@dataclass
class WadPatch:
    game: str  # the game WAD's absolute path
    size: int
    toc_sha256: str  # SHA-256 of the WAD's header and table of contents
    slots: List[SlotPatch] = field(default_factory=list)


@dataclass
class Patch:
    """The new bytes of every changed slot, per game WAD.

    WADs come in the order they are written: the hosts (Global, the maps)
    first and the champions' WADs last, so the game never sees a champion's
    skin0 link before the files it links to are in place.
    """
    wads: List[WadPatch]
    skins: List[str]  # the packages it holds
    final_dir: str = ""  # the game's DATA/FINAL the WADs are in
    prepared: bool = False  # built ahead, before the threshold

    @property
    def size(self) -> int:
        return sum(s.csz for w in self.wads for s in w.slots)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# What a custom skin brings of its own: textures, static meshes, skeletons, animations
_CUSTOM_SKIN_ASSETS = (b"DDS ", b"TEX\x00", b"r3d2Mesh", b"r3d2sklt", b"r3d2anmd", b"r3d2canm")


def _wkey(path: str) -> str:
    """A game path as a key (Windows paths ignore case)."""
    return os.path.normcase(os.path.abspath(path))


@dataclass
class _Package:
    champion: str  # as the package names its WAD (Annie in WAD/Annie.wad.client)
    mod_files: Dict[int, Tuple[str, bytes]]  # path hash -> (WAD name, decompressed bytes)


def read_package(path: Path) -> _Package:
    """The files of a skin package, and the champion whose skin 0 it is.

    Raises NotASkin before decompressing anything when no WAD in it holds a
    champion's skin0.bin (a custom mod: read by mods.read_mod_files).
    """
    from .mods import _layer_order

    wads: List[Tuple[str, bytes, dict]] = []
    try:
        rank = _layer_order(path)
        with zipfile.ZipFile(path) as zf:
            found = []
            for zi in zf.infolist():
                if zi.filename.lower().endswith(".wad.client"):
                    parts = zi.filename.replace("\\", "/").split("/")
                    folder = parts[0].lower() if len(parts) > 1 else "wad"
                    layer = "base" if folder == "wad" else folder[4:] if folder.startswith("wad_") else folder
                    found.append((rank.get(layer, 0 if layer == "base" else len(rank) + 1), layer, zi.filename))
            # The base layer first, then the others by priority: a later layer's file wins
            for _rank, _layer, name in sorted(found):
                raw = zf.read(name)
                wads.append((os.path.basename(name), raw, wad_toc_data(raw)))
    except (zipfile.BadZipFile, ValueError, struct.error) as e:
        raise PackageError(f"{path.name}: not a readable skin package ({e})") from e
    hashes = set().union(*(toc.keys() for _w, _r, toc in wads)) if wads else set()
    champion = next((wname.split(".", 1)[0] for wname, _r, _t in wads
                     if path_hash(f"data/characters/{wname.split('.', 1)[0]}/skins/skin0.bin") in hashes), None)
    if champion is None:
        raise NotASkin(f"{path.name}: no champion's skin0.bin in it ({', '.join(w for w, _r, _t in wads) or 'no WAD'})")
    mod_files: Dict[int, Tuple[str, bytes]] = {}
    try:
        for wname, raw, toc in wads:
            for ph, e in toc.items():
                mod_files[ph] = (wname, read_entry(raw, e))
    except (ValueError, struct.error) as e:
        raise PackageError(f"{path.name}: not a readable skin package ({e})") from e
    return _Package(champion, mod_files)


def read_entry(raw: bytes, e: dict, subchunk_toc: Optional[bytes] = None,
               head: Optional[bytes] = None, raw_toc: Optional[bytes] = None) -> bytes:
    """The bytes of TOC entry *e* of the WAD *raw* (decompressed when zstd)."""
    chunk = raw[e["off"]:e["off"] + e["csz"]]
    if e["type"] == 4 and subchunk_toc is not None and head is not None and raw_toc is not None:
        first, count = subchunk_meta(head, raw_toc, e["idx"])
        return decompress_subchunks(chunk, first, count, subchunk_toc)
    return decompress(chunk) if e["type"] in (3, 4) else chunk


# One object index per game folder and index folder, for the session
_GAME_INDEXES: Dict[Tuple[str, str], object] = {}
_GAME_INDEXES_LOCK = threading.Lock()


def shared_game_index(final_dir: Path, index_dir: Optional[Path]):
    """The object index of a game folder, shared by every builder for the session."""
    from .objindex import GameIndex

    key = (str(final_dir), str(index_dir))
    with _GAME_INDEXES_LOCK:
        if key not in _GAME_INDEXES:
            _GAME_INDEXES[key] = GameIndex(Path(final_dir), index_dir)
        return _GAME_INDEXES[key]


class PatchBuilder:
    """Places skin packages in the game's WADs, all in one patch.

    *final_dir* is the game's DATA/FINAL folder, *map_id* the map of the game
    (banks only find lent slots on Summoner's Rift and ARAM), *cache_dir*
    where aligned chunks are kept between builds (None: no cache).
    """

    def __init__(self, final_dir: Path, map_id: Optional[int], cache_dir: Optional[Path] = None,
                 index_dir: Optional[Path] = None, cancelled: Optional[Callable[[], bool]] = None,
                 plan_dir: Optional[Path] = None):
        self.final_dir = Path(final_dir)
        self.index_dir = index_dir
        # Where packages' placements are kept (plans.py); None: every package is placed anew
        self.plans = None
        if plan_dir is not None:
            from .plans import shared_plans
            self.plans = shared_plans(plan_dir, self.final_dir)
        self.cancelled = cancelled
        self.champions_dir = self.final_dir / "Champions"
        self.map_id = map_id
        self.chunks = ChunkMaker(cache_dir)
        self.chunks.check = self.check
        self.global_wad = os.path.abspath(self.final_dir / "Global.wad.client")
        global_ents = cached_toc(self.global_wad)
        # Pool of Global.wad.client slots the BINs borrow
        self.pool: List[Tuple[str, int, dict]] = []
        for p in GLOBAL_BORROW_SLOTS:
            ph = path_hash(p)
            e = global_ents.get(ph)
            if e and e["type"] == 3 and not e["dup"]:
                self.pool.append((p, ph, e))
        # What the packages placed so far hold
        self.used_pool: Set[int] = set()
        self.used_slots: Set[Tuple[str, int]] = set()
        self.chunks_by_wad: Dict[str, Tuple[str, List[Tuple[dict, bytes]]]] = {}
        self.map_bin: Optional[Tuple[str, dict, bytes, bytes]] = None  # (map WAD, slot, game's BIN, current BIN)
        self.map_rebuilt = False  # GameData rebuilt the map's BIN (not only same-length bank paths)
        # The slots kept for the map's BIN (reserve_map_bin): (pool, slots)
        self._map_bin_reserved: Tuple[Set, Set] = (set(), set())
        # Whether the package being placed used the map: a file of its WADs, a
        # slot it lends, a file left out for being another map's. Its plan is
        # then kept for this map only (plans.package_keys)
        self.map_dependent = False
        # Only kept placements are used: a package without one that fits is
        # left out, where placing it anew takes seconds (add_kept)
        self.kept_only = False
        self._game_index = None
        self._game_reader = None
        self.skins: List[str] = []
        self._wad_slots: Dict[str, Tuple[dict, Set[int]]] = {}
        self._game_wads: Optional[Dict[str, str]] = None
        self._host_pool = None

    # -- the game's archives

    def game_wad(self, name: str) -> Optional[str]:
        """The game WAD a mod's WAD named *name* replaces files of. A language's
        WAD the client does not have (Map11.ja_JP) is the client's own language's
        (Map11.fr_FR): the paths in both are the same."""
        from .mods import _LOCALE

        if self._game_wads is None:
            self._game_wads = {}
            for folder, _dirs, files in os.walk(self.final_dir):
                for f in files:
                    if f.lower().endswith(".wad.client"):
                        self._game_wads.setdefault(f.lower(), os.path.abspath(os.path.join(folder, f)))
        found = self._game_wads.get(name.lower())
        if found is None:
            m = _LOCALE.match(name)
            if m:
                same_base = [p for n, p in self._game_wads.items()
                             if (lm := _LOCALE.match(n)) and lm.group("base").lower() == m.group("base").lower()]
                if len(same_base) == 1:
                    found = same_base[0]
        return found

    def sibling_wads(self, wad: str) -> List[str]:
        """The game's other WADs of the same champion or map as *wad*, in its
        folder: its language's (Ezreal.fr_FR.wad.client for Ezreal.wad.client),
        or its base."""
        self.game_wad("global.wad.client")  # lists the game's WADs
        base = os.path.basename(wad).split(".")[0].lower()
        folder, me = os.path.normcase(os.path.dirname(wad)), os.path.normcase(wad)
        return [p for n, p in sorted(self._game_wads.items())
                if n.split(".")[0] == base and os.path.normcase(os.path.dirname(p)) == folder
                and os.path.normcase(p) != me]

    def base_wad(self, wad: str) -> Optional[str]:
        """A language's WAD's base WAD (Map11.wad.client for Map11.fr_FR.wad.client)."""
        from .mods import _LOCALE

        m = _LOCALE.match(os.path.basename(wad))
        if not m:
            return None
        base = os.path.join(os.path.dirname(wad), m.group("base") + ".wad.client")
        return base if os.path.exists(base) else None

    def check(self) -> None:
        """Raises BuildCancelled when the build was called off."""
        if self.cancelled is not None and self.cancelled():
            raise BuildCancelled()

    def game_index(self):
        """Which game BIN declares each object (objindex.GameIndex)."""
        if self._game_index is None:
            self._game_index = shared_game_index(self.final_dir, self.index_dir)
        return self._game_index

    def game_reader(self):
        """The game's own copy of objects, for GameData references."""
        from .objindex import GameReader

        if self._game_reader is None:
            self._game_reader = GameReader(self.game_index())
        return self._game_reader

    def host_pool(self):
        """Global.wad.client's slots a custom mod's files may borrow."""
        from .mods import HostPool

        if self._host_pool is None:
            from .mods import font_hosts

            self._host_pool = HostPool(*self._slots(self.global_wad), wad=self.global_wad).with_slots(
                *font_hosts(self), shared=True)
        return self._host_pool

    def client_locales(self) -> Set[str]:
        """The languages the client is in (lowercase: fr_fr), by its WADs' names."""
        from .mods import _LOCALE

        self.game_wad("global.wad.client")  # lists the game's WADs
        return {m.group("locale").lower() for m in map(_LOCALE.match, self._game_wads) if m}

    def champion_wads(self, champions) -> Dict[str, List[str]]:
        """{champion: its WADs} (every language the client has) for these
        champions (lowercase names), those the game has."""
        self.game_wad("global.wad.client")  # lists the game's WADs
        out: Dict[str, List[str]] = {}
        for name, path in sorted(self._game_wads.items()):
            parts = os.path.normcase(path).split(os.sep)
            champion = name.split(".")[0]
            if champion in champions and len(parts) > 1 and parts[-2] == "champions":
                out.setdefault(champion, []).append(path)
        return out

    # -- slots

    def _slots(self, path: str) -> Tuple[dict, Set[int]]:
        """The table of the WAD at `path`, and the data offsets more than one
        entry shares (writing such a slot would change them all)."""
        key = _wkey(path)
        if key not in self._wad_slots:
            ents = cached_toc(path)
            seen: Dict[int, int] = {}
            for e in ents.values():
                seen[e["off"]] = seen.get(e["off"], 0) + 1
            self._wad_slots[key] = (ents, {off for off, n in seen.items() if n > 1})
        return self._wad_slots[key]

    # -- placing one package

    def add(self, package_path: Path) -> bool:
        """Place one package; False (and the patch unchanged) when it cannot be placed.
        Raises BuildCancelled when the build is called off.

        A package keeps several placements (plans.py): its own, made alone,
        and those made around other packages or from another state of the
        map's BIN. One is used whenever its slots are free in this build and,
        if it edits the map's BIN, the BIN is as it found it: a placement made
        next to a whole selection serves every smaller one, so selecting or
        deselecting a mod places nothing again."""
        self.check()
        keys: List[str] = []
        tag = self._map_bin_tag()
        if self.plans is not None:
            from .plans import package_keys, variant_keys

            keys = package_keys(Path(package_path), self.map_id)
            # Its own placement, those made around other packages (whatever
            # the map's BIN is: they leave it alone), then those that edit the
            # map's BIN from the state it is in
            others = variant_keys(keys[0], "") + (variant_keys(keys[0], tag) if tag else []) if keys else []
            for key in keys + others:
                if self._place_planned(key, Path(package_path).name, tag):
                    return True
        if self.kept_only:
            return False
        self.map_dependent = False
        before = (set(self.used_pool), set(self.used_slots), self.map_bin, self.map_rebuilt)
        try:
            from .mods import is_modpkg

            try:
                # A .modpkg goes by the general rules (its files are not a skin
                # package's WAD archive)
                skin = None if is_modpkg(Path(package_path)) else read_package(Path(package_path))
            except NotASkin:
                skin = None
            placed = None
            if skin is not None:
                try:
                    placed = self._place_skin(skin, Path(package_path))
                except (GameFilesPatched, BuildCancelled):
                    raise
                except Exception as e:  # noqa: BLE001 - the general rules place what the skin rules do not
                    # A custom skin with its own meshes and textures, or one too big for
                    # the skin rules' slots
                    log.info(f"[WADALIGN] {Path(package_path).name}: not a skin the skin rules place ({e}): "
                             "placed as a mod")
            if placed is None:
                placed = self._place_mod(Path(package_path))
        except BuildCancelled:
            raise
        except Exception as e:  # noqa: BLE001 - a broken package (zstd, zip, PROP...) leaves only itself out
            log.warning(f"[WADALIGN] Left out {Path(package_path).name}: {type(e).__name__}: {e}")
            return False
        chunks, used_pool, used_slots, map_bin, *rebuilt = placed
        for wad_path, slot, data in chunks:
            self.chunks_by_wad.setdefault(_wkey(wad_path), (os.path.abspath(wad_path), []))[1].append((slot, data))
        self.used_pool = used_pool
        self.used_slots = used_slots
        self.map_bin = map_bin
        self.map_rebuilt = self.map_rebuilt or bool(rebuilt and rebuilt[0])
        self.skins.append(Path(package_path).name)
        if keys:
            self._keep_placement(keys, tag, chunks, used_pool - before[0], used_slots - before[1], before)
        return True

    def add_kept(self, package_path: Path) -> bool:
        """Place one package from a placement it keeps, or not at all (the
        patch unchanged): nothing is placed anew, so this takes milliseconds
        where add may take seconds. When it edits the map's BIN, the BIN must
        find its slots too."""
        state = (set(self.used_pool), set(self.used_slots),
                 {k: (path, list(chunks)) for k, (path, chunks) in self.chunks_by_wad.items()},
                 self.map_bin, self.map_rebuilt, list(self.skins), self._map_bin_reserved)
        kept_only, self.kept_only = self.kept_only, True
        try:
            if not self.add(package_path):
                return False
            edited = self.map_bin is not state[3] and self.map_bin is not None and self.map_bin[3] != self.map_bin[2]
            if edited and self.map_rebuilt and self._place_map_bin() is None:
                (self.used_pool, self.used_slots, self.chunks_by_wad, self.map_bin, self.map_rebuilt,
                 self.skins, self._map_bin_reserved) = state
                return False
            return True
        finally:
            self.kept_only = kept_only

    def _map_bin_tag(self) -> str:
        """What tells the state of the map's BIN: empty while it is the game's
        own, else a hash of its bytes as the packages placed so far leave it."""
        if self.map_bin is None or self.map_bin[3] == self.map_bin[2]:
            return ""
        return hashlib.sha1(self.map_bin[3]).hexdigest()[:16]

    def _keep_placement(self, keys: List[str], tag: str, chunks, used_pool, used_slots, before) -> None:
        """Keep the placement just made, for the next builds: under the
        package's own key when it was made alone on the game's own BIN and
        leaves it alone; else as one of its variants (plans.variant_keys),
        with the map's BIN as it leaves it."""
        from .plans import Plan, variant_keys

        try:
            index = self.game_index()
            edits_bin = self.map_bin is not before[2] or self.map_rebuilt != before[3]
            tables = {w: index.toc_id(w) for w in {os.path.abspath(w) for w, _s, _d in chunks}}
            meta: Dict[str, object] = {}
            attachment = b""
            if edits_bin and self.map_bin is not None:
                attachment = self.map_bin[3]
                meta = {"map_wad": os.path.relpath(self.map_bin[0], self.final_dir).replace(os.sep, "/"),
                        "map_rebuilt": bool(self.map_rebuilt), "bin_before": tag}
                tables[os.path.abspath(self.map_bin[0])] = index.toc_id(self.map_bin[0])
            tables.setdefault(self.global_wad, index.toc_id(self.global_wad))  # of this game version, whatever it writes
            alone = not before[0] and not before[1] and not tag
            own = keys[0] if self.map_dependent else keys[-1]
            if alone and not edits_bin:
                key = own
            else:
                # The first variant not kept yet, else the oldest is replaced.
                # One that leaves the map's BIN alone serves whatever its state
                variants = variant_keys(keys[0], tag if edits_bin else "")
                free = [k for k in variants if not self.plans.is_current(k, index.toc_id)]
                key = free[0] if free else self.plans.oldest(variants)
            self.check()  # nothing read once the build was called off is kept
            self.plans.put(key, Plan(list(chunks), set(used_pool), set(used_slots), tables, meta, attachment))
        except OSError as e:
            log.debug(f"[WADALIGN] Could not keep a placement: {e}")

    def is_champion_package(self, package_path: Path) -> bool:
        """Whether the package has files for a champion's WADs (a skin, a
        champion's sounds or effects): read from its table of contents."""
        from .mods import package_wads

        for name in package_wads(Path(package_path)):
            wad = self.game_wad(name)
            if wad and "champions" in os.path.normcase(wad).split(os.sep):
                return True
        return False

    def add_base(self, packages: List[Path]) -> List[bool]:
        """Place the packages every game of a selection shares (the map, font,
        announcer, interface mods: all but the champion's), each from its own
        kept placement (add), in an order that only depends on the packages:
        the map's BIN then goes through the same states whichever of them are
        selected with it. Whether each was placed."""
        from .plans import package_key

        packages = [Path(p) for p in packages]
        order = sorted(range(len(packages)), key=lambda i: (package_key(packages[i], None) or "", i))
        placed = [False] * len(packages)
        for i in order:
            placed[i] = self.add(packages[i])
        return placed

    def _place_planned(self, key: str, label: str, tag: str = "") -> bool:
        """Places a package from the placement kept under *key*: when it was
        made on this game version, none of its slots is taken in this build,
        and the map's BIN, if it edits it, is in the state it was made from
        (*tag*). False otherwise."""
        plan = self.plans.get(key, self.game_index().toc_id)
        if plan is None or plan.meta.get("group"):
            return False
        if plan.used_pool & self.used_pool or plan.used_slots & self.used_slots:
            return False
        map_bin = None
        if plan.attachment:
            if plan.meta.get("bin_before", "") != tag or self.map_id is None or not plan.meta.get("map_wad"):
                return False
            if self.map_bin is not None:
                map_bin = self.map_bin[:3] + (plan.attachment,)
            else:
                map_wad = os.path.abspath(self.final_dir / str(plan.meta["map_wad"]))
                slot = self._slots(map_wad)[0].get(
                    path_hash(f"data/maps/shipping/map{self.map_id}/map{self.map_id}.bin"))
                if slot is None:
                    return False
                with open(map_wad, "rb") as fh:
                    fh.seek(slot["off"])
                    chunk = fh.read(slot["csz"])
                if holds_patch(chunk):
                    return False  # the game's own BIN is not there to start from
                map_bin = (map_wad, slot, decompress(chunk), plan.attachment)
        for wad_path, slot, data in plan.chunks:
            self.chunks_by_wad.setdefault(_wkey(wad_path), (os.path.abspath(wad_path), []))[1].append((slot, data))
        self.used_pool |= plan.used_pool
        self.used_slots |= plan.used_slots
        if map_bin is not None:
            self.map_bin = map_bin
            self.map_rebuilt = self.map_rebuilt or bool(plan.meta.get("map_rebuilt"))
        self.skins.append(label)
        log.debug(f"[WADALIGN] Placed {label} from its kept placement: {len(plan.chunks)} slot(s)")
        return True

    def _place_skin(self, skin: _Package, path: Path):
        """A skin package, with its GameData edits when it has any: those of its
        own files before it is placed, those of the game's BINs after."""
        from .gamedata import read_declarations
        from .mods import ModFile, ModPlacer

        try:
            has_gamedata = bool(read_declarations(path))
        except (ValueError, KeyError, zipfile.BadZipFile):
            has_gamedata = False
        if not has_gamedata:
            return self._place(skin, path.name)
        files = [ModFile(w, ph, d) for ph, (w, d) in skin.mod_files.items()]
        before = ModPlacer(self, set(self.used_pool), set(self.used_slots), path.name)
        for f in before.apply_gamedata(path, files, which="own"):
            skin.mod_files[f.ph] = (f.wad, f.data)
        chunks, used_pool, used_slots, map_bin = self._place(skin, path.name)
        after = ModPlacer(self, set(used_pool), set(used_slots), path.name)
        after.map_bin = map_bin
        game_files = [f for f in after.apply_gamedata(path, files, which="game") if f.ph not in skin.mod_files]
        if game_files:
            written = len(after.chunks)
            try:
                after.place(game_files)
            except ValueError as e:  # the skin goes in without them
                del after.chunks[written:]
                log.warning(f"[WADALIGN] {path.name}: its GameData edits of the game's BINs are left out: {e}")
        return list(chunks) + after.chunks, after.used_pool, after.used_slots, after.map_bin, after.map_rebuilt

    def _place_mod(self, path: Path):
        """A custom mod (a map, a font...): see mods.py."""
        from .mods import ModPlacer, read_mod_files

        from .mods import DeferredMisfit

        files = read_mod_files(path, self.check)
        for defer in (True, False):
            placer = ModPlacer(self, set(self.used_pool), set(self.used_slots), path.name, defer=defer)
            try:
                placer.place(placer.apply_gamedata(path, files))
                break
            except DeferredMisfit as e:
                log.info(f"[WADALIGN] {path.name}: placed again file by file ({e})")
        return placer.chunks, placer.used_pool, placer.used_slots, placer.map_bin, placer.map_rebuilt

    def _place(self, pkg: _Package, label: str):
        champion = pkg.champion
        mod_files = pkg.mod_files
        # Work on copies: a package that fails leaves the others' placement as it was
        used_pool = set(self.used_pool)
        used_slots = set(self.used_slots)
        map_bin = self.map_bin
        chunks: List[Tuple[str, dict, bytes]] = []

        champ_wad = os.path.abspath(self.champions_dir / f"{champion}.wad.client")
        if not os.path.exists(champ_wad):
            raise PackageError(f"the game has no {champion}.wad.client")
        champ_ents, _ = self._slots(champ_wad)
        # The game's locale: that of the champion's one locale WAD.
        locales = [
            n[len(champion) + 1:-len(".wad.client")] for n in os.listdir(self.champions_dir)
            if n.lower().startswith(champion.lower() + ".") and n.lower().endswith(".wad.client")
            and n.lower() != f"{champion.lower()}.wad.client"
        ]
        locale = locales[0] if len(locales) == 1 else None

        def alloc_global_slot(min_usz: int, min_csz: int) -> Tuple[str, int, dict]:
            # Pick smallest fitting slot to conserve big slots
            cands = [
                (e["usz"], e["csz"], p, ph, e)
                for p, ph, e in self.pool
                if ph not in used_pool and e["usz"] >= min_usz and prefix_budget(e["csz"]) >= min_csz
            ]
            if not cands:
                raise ValueError(f"no unused Global.wad.client slot fits usz>={min_usz:,}, csz>={min_csz:,}")
            cands.sort()
            _, _, p, ph, e = cands[0]
            used_pool.add(ph)
            return p, ph, e

        def free_slot(path: str, ph: int, size: int) -> Optional[dict]:
            """The zstd slot `ph` of WAD `path` when it is free and holds `size` bytes."""
            if not os.path.exists(path):
                return None
            ents, shared_offs = self._slots(path)
            e = ents.get(ph)
            if (e and e["type"] == 3 and not e["dup"] and e["off"] not in shared_offs
                    and (_wkey(path), ph) not in used_slots and e["usz"] >= size):
                return e
            return None

        def take(path: str, ph: int) -> None:
            if (_wkey(path), ph) in used_slots:
                raise PackageError(f"another skin in this game already uses {os.path.basename(path)}'s slot {ph:#018x}")
            used_slots.add((_wkey(path), ph))

        skin0_path = f"data/characters/{champion.lower()}/skins/skin0.bin"
        anim0_path = f"data/characters/{champion.lower()}/animations/skin0.bin"
        skin0_ph = path_hash(skin0_path)
        anim0_ph = path_hash(anim0_path)
        replacements: Dict[str, str] = {}

        # A custom skin's own textures, meshes, skeletons and animations, which
        # these rules do not place: the general mod rules host them and point
        # the BINs at them, where these rules would leave them out. Rose's own
        # skin packages have none (their other files, the interface's BINs and
        # voice packs, these rules leave out on purpose)
        foreign = [ph for ph, (wname, dec) in mod_files.items()
                   if wname.lower().startswith(champion.lower() + ".") and dec.startswith(_CUSTOM_SKIN_ASSETS)]
        if foreign:
            raise PackageError(f"{len(foreign)} of its files are not a skin's (its own textures, meshes or effects)")

        # 1. Handle non-skin0 entries first (animations, .skn, .bnk)
        skin0_raw = mod_files[skin0_ph][1]
        # Plaintext paths referenced inside skin0.bin, to match hash -> original path
        hash_to_path: Dict[int, str] = {anim0_ph: f"DATA/Characters/{champion}/Animations/Skin0.bin"}
        for m in re.finditer(rb"[A-Za-z0-9_/\.-]{8,180}\.(?:bin|skn|skl|bnk|wpk|tex|dds)", skin0_raw, re.I):
            s = m.group(0).decode("latin1")
            hash_to_path[path_hash(s)] = s
            # Also map localized VO path (/VO/en_US/ -> /VO/<locale>/)
            if "/vo/en_us/" in s.lower():
                for loc in VO_LOCALES:
                    ls = re.sub(r"/vo/en_us/", f"/vo/{loc.lower()}/", s.lower())
                    hash_to_path[path_hash(ls)] = s

        banks: List[Tuple[str, int, bytes, Optional[str]]] = []
        shared_banks: List[Tuple[str, int, bytes]] = []
        own_bins: List[Tuple[int, bytes]] = []
        for ph, (wname, dec) in mod_files.items():
            if ph == skin0_ph:
                continue
            magic = dec[:4]
            orig_path = hash_to_path.get(ph)
            if not wname.lower().startswith(champion.lower() + "."):  # a shared WAD's file
                if magic == b"BKHD":
                    shared_banks.append((wname, ph, dec))
                else:
                    log.debug(f"[WADALIGN] {label}: skipped {wname} {ph:#x} ({magic!r}): only banks of shared WADs are applied")
                continue
            if magic == SKN_MAGIC:
                slot = champ_ents.get(ph)
                if slot is None:
                    raise PackageError(f"mesh {orig_path or hex(ph)} has no slot in {champion}.wad.client")
                take(champ_wad, ph)
                trimmed = trim_skn_to_fit(dec, slot["usz"])
                aligned, lv, mode = self.chunks.aligned(trimmed, slot, f"{champion}|skn|{ph}", min_level=19)
                chunks.append((champ_wad, slot, aligned))
                log.debug(f"[WADALIGN] {label}: mesh {orig_path or hex(ph)} in place ({mode}, lv{lv})")
            elif magic == b"PROP" and orig_path is None and ph != anim0_ph and ph in champ_ents:
                # A BIN of the game's own the package changes where it is, which
                # skin0.bin does not name: another character's skin0.bin (Zyra's
                # plants, Malzahar's Voidling). Placed at its own path, after skin0.bin
                own_bins.append((ph, dec))
            elif magic == b"PROP":  # animations/skin0.bin
                est_csz = len(make_frame(dec, 3)) + 64
                gpath, gph, gslot = alloc_global_slot(len(dec) + 21, est_csz)
                padded = pad_prop_exact(dec, gslot["usz"])
                aligned, lv, mode = self.chunks.aligned(padded, gslot, f"Global|prop|{gph}")
                chunks.append((self.global_wad, gslot, aligned))
                if orig_path:
                    replacements[orig_path] = gpath
                    replacements[f"DATA/Characters/{champion.lower()}/Animations/Skin0.bin"] = gpath
                log.debug(f"[WADALIGN] {label}: BIN {orig_path or hex(ph)} -> {gpath} ({mode}, lv{lv})")
            elif magic == b"BKHD":  # Wwise events bank: hosted below, largest first
                banks.append((wname, ph, dec, orig_path))
            else:
                log.debug(f"[WADALIGN] {label}: skipped {ph:#x} ({magic!r}, {len(dec):,} B)")

        # The skin's events banks, largest first: in their own slot when they fit,
        # else in an _events.bnk slot of the champion's WAD (another skin's, or one
        # whose bank the package moves out), else in one of the map's
        # MAP_EVENTS_DONORS. skin0.bin is pointed at where each went.
        moved_out: Set[str] = set()
        referenced = skin0_raw.lower()
        champ_events = [
            f"ASSETS/Sounds/Wwise2016/SFX/Characters/{champion}/Skins/{s}/{champion}_{s}_{kind}_events.bnk"
            for s in ["Base"] + [f"Skin{n}" for n in range(1, 100)]
            for kind in ("SFX", "MUS")
        ]

        def bank_slots(wname: str, orig_path: str, size: int) -> List[Tuple[str, str, int, dict]]:
            own = [(champ_wad, orig_path)] if wname.lower() == os.path.basename(champ_wad).lower() else []
            lent = [
                (champ_wad, p) for p in champ_events
                if p.lower() != orig_path.lower()
                and (p.lower().encode("latin1") not in referenced or p.lower() in moved_out)
            ]
            on_map = [(os.path.join(self.final_dir, rel), p) for rel, p in MAP_EVENTS_DONORS.get(self.map_id, [])]
            out = []
            for tier in (own, lent, on_map):
                rows = []
                for wad_path, p in tier:
                    sph = path_hash(p)
                    e = free_slot(wad_path, sph, size)
                    if e:
                        rows.append((e["usz"], wad_path, p, sph, e))
                out += [r[1:] for r in sorted(rows, key=lambda r: r[0])]
            return out

        for wname, ph, dec, orig_path in sorted(banks, key=lambda b: -len(b[2])):
            if not orig_path:
                raise PackageError(f"bank {ph:#018x}: skin0.bin does not name it, so nothing would load it")
            for wad_path, target, sph, slot in bank_slots(wname, orig_path, len(dec)):
                try:
                    aligned, lv, mode = self.chunks.aligned_bnk(dec, slot, target, f"{os.path.basename(wad_path)}|bnk|{sph}")
                except ValueError:
                    continue  # the zstd frame does not fit this slot's budget
                break
            else:
                self.map_dependent = True  # another map may lend a slot that holds it
                log.warning(f"[WADALIGN] {label}: left out bank {orig_path}: no _events.bnk slot holds its "
                            f"{len(dec):,} B on map {self.map_id} (the game's own sound plays)")
                continue
            if _wkey(wad_path) != _wkey(champ_wad):
                self.map_dependent = True  # a slot the map lends
            used_slots.add((_wkey(wad_path), sph))
            chunks.append((wad_path, slot, aligned))
            if target.lower() != orig_path.lower():
                replacements[orig_path] = target
                moved_out.add(orig_path.lower())
            log.debug(f"[WADALIGN] {label}: bank {orig_path} -> {target} in {os.path.basename(wad_path)} ({mode}, lv{lv})")

        # The package's shared banks (such as Common.wad.client's killstreak bank):
        # back in their own slot when they fit, else in one of the map's
        # SHARED_BANK_DONORS, a path exactly as long as theirs that the map's BIN
        # is pointed at by swapping the string in place.
        if shared_banks and self.map_id is None:
            log.warning(f"[WADALIGN] {label}: left out its shared banks: the game's map is not known")
            shared_banks = []
        if shared_banks:
            self.map_dependent = True  # they go in the map's lent slots, by its BIN
            map_wad = os.path.abspath(self.final_dir / "Maps" / "Shipping" / f"Map{self.map_id}.wad.client")
            map_bin_name = f"data/maps/shipping/map{self.map_id}/map{self.map_id}.bin"
            if map_bin is None:
                map_bin_slot = self._slots(map_wad)[0][path_hash(map_bin_name)]
                with open(map_wad, "rb") as f:
                    f.seek(map_bin_slot["off"])
                    game_bin = decompress(f.read(map_bin_slot["csz"]))
                map_bin = (map_wad, map_bin_slot, game_bin, game_bin)
            current_bin = map_bin[3]
            map_bin_low = current_bin.lower()
            bin_paths = {
                path_hash(m.group(0).decode("latin1")): m.group(0)
                for m in re.finditer(rb"[A-Za-z0-9_/\.\-]{8,200}\.bnk", map_bin[2])
            }

            def as_written(path: str) -> bytes:
                """`path` with its folder written as the map BIN writes it (it compresses better)."""
                folder, _, name = path.rpartition("/")
                at = map_bin_low.find(folder.lower().encode() + b"/")
                return (current_bin[at:at + len(folder) + 1] if at >= 0 else (folder + "/").encode()) + name.encode()

            new_map_bin = current_bin
            for wname, ph, dec in shared_banks:
                orig = bin_paths.get(ph)
                if orig is None:
                    raise PackageError(f"{wname} bank {ph:#018x}: {map_bin_name} does not name it")
                hosted = None
                for folder in (self.final_dir / "Maps" / "Shipping", self.final_dir, self.champions_dir):
                    own_wad = os.path.abspath(folder / wname)
                    own = free_slot(own_wad, ph, len(dec))
                    if own:
                        try:
                            aligned, lv, mode = self.chunks.aligned_bnk(dec, own, orig.decode("latin1"), f"{wname}|bnk|{ph}")
                            hosted = (own_wad, ph, own, orig)
                        except ValueError:
                            pass
                        break
                for rel, p in [] if hosted else SHARED_BANK_DONORS.get(self.map_id, []):
                    if "{locale}" in rel:
                        if locale is None:
                            continue
                        rel = rel.format(locale=locale)
                    target = as_written(p)
                    wad_path = os.path.abspath(os.path.join(self.final_dir, rel))
                    sph = path_hash(p)
                    slot = free_slot(wad_path, sph, len(dec)) if len(target) == len(orig) else None
                    if slot is None:
                        continue
                    try:
                        aligned, lv, mode = self.chunks.aligned_bnk(dec, slot, p, f"{os.path.basename(wad_path)}|bnk|{sph}")
                    except ValueError:
                        continue
                    hosted = (wad_path, sph, slot, target)
                    break
                if hosted is None:
                    log.warning(f"[WADALIGN] {label}: left out shared bank {orig.decode('latin1')}: no slot holds "
                                f"its {len(dec):,} B on map {self.map_id} (the game's own sound plays)")
                    continue
                wad_path, sph, slot, target = hosted
                used_slots.add((_wkey(wad_path), sph))
                chunks.append((wad_path, slot, aligned))
                if target != orig:
                    new_map_bin = new_map_bin.replace(orig, target)
                log.debug(f"[WADALIGN] {label}: shared bank {orig.decode('latin1')} -> "
                          f"{target.decode('latin1')} in {os.path.basename(wad_path)} ({mode}, lv{lv})")
            map_bin = (map_bin[0], map_bin[1], map_bin[2], new_map_bin)

        # 2. Rewrite paths in skin0.bin and host it in Global.wad.client: whole
        # when a slot holds it, else split in as few parts as the slots hold.
        rewritten_skin0 = replace_prop_string_values(skin0_raw, replacements)
        hosts = None
        for n_parts in range(1, 5):
            parts = split_prop(rewritten_skin0, n_parts)
            taken = set(used_pool)
            try:
                hosts = [(part, *alloc_global_slot(len(part) + 21, len(make_frame(part, 3)) + 64)) for part in parts]
                break
            except ValueError:
                used_pool.clear()
                used_pool.update(taken)
        if hosts is None:
            raise PackageError(f"{skin0_path} ({len(rewritten_skin0):,} B) does not fit Global's slots, even in 4 parts")
        links: List[str] = []
        for part, gpath, gph, gslot in hosts:
            padded = pad_prop_exact(part, gslot["usz"])
            aligned, lv, mode = self.chunks.aligned(padded, gslot, f"Global|skin0|{gph}")
            chunks.append((self.global_wad, gslot, aligned))
            links.append(gpath)

        # 3. A small PROP stub in <Champion>.wad.client's skin0.bin, linking the Global part(s) in order
        champ_s0_slot = champ_ents[skin0_ph]
        take(champ_wad, skin0_ph)
        stub = b"PROP" + struct.pack("<II", 3, len(links))
        for link in links:
            link_b = link.encode("latin1")
            stub += struct.pack("<H", len(link_b)) + link_b
        stub += struct.pack("<I", 0)
        padded_stub = pad_prop_exact(stub, champ_s0_slot["usz"])
        aligned_stub, lv, mode = self.chunks.aligned(padded_stub, champ_s0_slot, f"{champion}|stub|{skin0_ph}")
        chunks.append((champ_wad, champ_s0_slot, aligned_stub))

        # 4. The other characters' BINs, at their own paths: in their own slot
        # when they fit, else hosted in Global and linked from it like skin0.bin.
        # The same path in the map's WADs gets the same (_map_twins)
        for ph, dec in own_bins:
            before = (set(used_pool), set(used_slots), len(chunks))
            twins, on_maps = self._map_twins(ph, used_slots)
            try:
                written = self._place_own_bin(ph, dec, champion, [(champ_wad, champ_ents[ph])] + twins, label,
                                              take, alloc_global_slot, used_pool, chunks)
            except ValueError as e:
                used_pool.clear()
                used_pool.update(before[0])
                used_slots.clear()
                used_slots.update(before[1])
                del chunks[before[2]:]
                log.warning(f"[WADALIGN] {label}: left out BIN {ph:#018x} (another character's): {e}")
                continue
            if on_maps and self.map_id is not None:
                # Which copies it goes in depends on the map (one played
                # without a copy is no placement for one with it)
                self.map_dependent = True

        log.info(f"[WADALIGN] Placed {label} ({champion}): skin0.bin in {len(links)} Global slot(s), "
                 f"{len(chunks)} slot(s) in all")
        return chunks, used_pool, used_slots, map_bin

    def _map_twins(self, ph: int, used_slots: Set[Tuple[str, int]]) -> Tuple[List[Tuple[str, dict]], bool]:
        """The free zstd slots of path *ph* in the map's WADs (every map's when
        the map is not known), and whether any map's WAD has the path. The game
        ships some sub-characters' BINs there too, the same bytes as in the
        champion's WAD: Malzahar's Voidling, Zyra's seeds, Zed's shadow,
        Syndra's spheres in Map11; Shaco's box in Map11, Map12 and Map30. With
        only the champion's copy written, players saw the Voidling and the seeds
        keep the game's skin (Rose #628, #634), so the game is taken to read
        the map's copy; written in both, either serves."""
        maps_dir = self.final_dir / "Maps" / "Shipping"
        try:
            names = sorted(os.listdir(maps_dir))
        except OSError:
            return [], False
        this_map = f"map{self.map_id}." if self.map_id is not None else "map"
        out, on_maps = [], False
        for name in names:
            low = name.lower()
            if not (low.startswith("map") and low.endswith(".wad.client")):
                continue
            path = os.path.abspath(maps_dir / name)
            ents, shared_offs = self._slots(path)
            e = ents.get(ph)
            if e is None:
                continue
            on_maps = True
            if (low.startswith(this_map) and e["type"] == 3 and not e["dup"] and e["off"] not in shared_offs
                    and (_wkey(path), ph) not in used_slots):
                out.append((path, e))
        return out, on_maps

    def _place_own_bin(self, ph: int, dec: bytes, champion: str, targets: List[Tuple[str, dict]], label: str,
                       take, alloc_global_slot, used_pool: Set[int], chunks: list) -> int:
        """Place another character's BIN at its own path, in each slot of
        *targets* ([(WAD, slot)]: the champion's, then the map's copies): in
        the slot when it fits, else in Global slots the slot links to. How many
        slots it went in. Raises ValueError when the champion's slot takes
        neither (the caller undoes what it took); a map's copy that takes
        neither stays the game's."""
        own_wad = targets[0][0]
        take(own_wad, ph)
        written = 0
        pending: List[Tuple[str, dict, str]] = []
        for wad_path, slot in targets:
            key = champion if wad_path == own_wad else os.path.basename(wad_path)
            try:
                padded = pad_prop_exact(dec, slot["usz"])
                aligned, lv, mode = self.chunks.aligned(padded, slot, f"{key}|bin|{ph}")
            except ValueError:
                pending.append((wad_path, slot, key))
                continue
            if wad_path != own_wad:
                take(wad_path, ph)
            chunks.append((wad_path, slot, aligned))
            written += 1
            log.debug(f"[WADALIGN] {label}: BIN {ph:#018x} in its own slot in "
                      f"{os.path.basename(wad_path)} ({mode}, lv{lv})")
        if not pending:
            return written
        hosts = None
        object_count = PropBin.parse(dec).object_count
        for n_parts in range(1, min(4, object_count) + 1):
            parts = split_prop(dec, n_parts)
            taken = set(used_pool)
            try:
                hosts = [(part, *alloc_global_slot(len(part) + 21, len(make_frame(part, 3)) + 64)) for part in parts]
                break
            except ValueError:
                used_pool.clear()
                used_pool.update(taken)
        if hosts is None:
            if pending[0][0] == own_wad:
                raise PackageError(f"{len(dec):,} B fit neither its slot nor Global's")
            for wad_path, _slot, _key in pending:
                log.warning(f"[WADALIGN] {label}: BIN {ph:#018x} stays the game's in "
                            f"{os.path.basename(wad_path)}: it fits neither its slot nor Global's")
            return written
        links = []
        for part, gpath, gph, gslot in hosts:
            aligned, lv, mode = self.chunks.aligned(pad_prop_exact(part, gslot["usz"]), gslot, f"Global|bin|{gph}")
            chunks.append((self.global_wad, gslot, aligned))
            links.append(gpath)
        stub = b"PROP" + struct.pack("<II", 3, len(links))
        for link in links:
            link_b = link.encode("latin1")
            stub += struct.pack("<H", len(link_b)) + link_b
        stub += struct.pack("<I", 0)
        for wad_path, slot, key in pending:
            try:
                aligned, lv, mode = self.chunks.aligned(pad_prop_exact(stub, slot["usz"]), slot, f"{key}|stub|{ph}")
            except ValueError as e:
                if wad_path == own_wad:
                    raise
                log.warning(f"[WADALIGN] {label}: BIN {ph:#018x} stays the game's in "
                            f"{os.path.basename(wad_path)}: {e}")
                continue
            if wad_path != own_wad:
                take(wad_path, ph)
            chunks.append((wad_path, slot, aligned))
            written += 1
            log.debug(f"[WADALIGN] {label}: BIN {ph:#018x} in {len(links)} Global slot(s), "
                      f"linked from {os.path.basename(wad_path)}")
        return written

    # -- the patch

    def _place_map_bin(self) -> Optional[List[Tuple[str, dict, bytes]]]:
        """The chunks of the map's BIN as the packages placed so far leave it
        (rebuilt: it is hosted like a mod's BIN), in the slots kept for it
        (reserve_map_bin) or others; None when no slots hold it. The slots it
        takes are the ones kept for it from then on."""
        from .mods import ModPlacer

        map_wad, slot, _, new_bin = self.map_bin
        # What an earlier version of it took is its own to take again
        self.used_pool = self.used_pool - self._map_bin_reserved[0]
        self.used_slots = self.used_slots - self._map_bin_reserved[1]
        self._map_bin_reserved = (set(), set())
        # The same BIN was placed before (the same mods edit it every game):
        # its chunks are kept by its bytes, and used again while their slots are free
        kept_key, kept = None, None
        if self.plans is not None:
            from .plans import RULES, Plan

            kept_key = "m" + hashlib.sha1(new_bin + f"|{self.map_id}|rules{RULES}".encode()).hexdigest()[:23]
            kept = self.plans.get(kept_key, self.game_index().toc_id)
            if kept is not None and (kept.used_pool & self.used_pool or kept.used_slots & self.used_slots):
                kept = None
        if kept is not None:
            self._map_bin_reserved = (set(kept.used_pool), set(kept.used_slots))
            self.used_pool = self.used_pool | kept.used_pool
            self.used_slots = self.used_slots | kept.used_slots
            return list(kept.chunks)
        placer = ModPlacer(self, set(self.used_pool), set(self.used_slots), f"Map{self.map_id} BIN")
        if not placer.place_hosted(map_wad, path_hash(f"data/maps/shipping/map{self.map_id}/map{self.map_id}.bin"),
                                   slot, new_bin):
            return None
        took = (placer.used_pool - self.used_pool, placer.used_slots - self.used_slots)
        if kept_key is not None:
            try:
                index = self.game_index()
                self.plans.put(kept_key, Plan(
                    list(placer.chunks), set(took[0]), set(took[1]),
                    {os.path.abspath(w): index.toc_id(w) for w, _s, _d in placer.chunks}))
            except OSError as e:
                log.debug(f"[WADALIGN] Could not keep the map BIN's placement: {e}")
        self._map_bin_reserved = took
        self.used_pool, self.used_slots = placer.used_pool, placer.used_slots
        return list(placer.chunks)

    def reserve_map_bin(self) -> None:
        """Keep now the slots the map's BIN needs, as the packages placed so
        far leave it: a package placed after them (a champion's skin, which
        takes every big slot it finds) leaves the BIN its place. The BIN is
        placed again, in those slots or others, once everything is (patch)."""
        if self.map_bin is None or self.map_bin[3] == self.map_bin[2] or not self.map_rebuilt:
            return
        self._place_map_bin()

    def patch(self) -> Patch:
        """The patch of everything placed, checked against the game's WADs."""
        chunks_by_wad = {k: (path, list(chunks)) for k, (path, chunks) in self.chunks_by_wad.items()}
        if self.map_bin is not None and self.map_bin[3] != self.map_bin[2] and self.map_rebuilt:
            placed = self._place_map_bin()
            if placed is None:
                log.warning("[WADALIGN] Left out the map BIN's edits: no slots hold it")
            for wad_path, wslot, data in placed or []:
                chunks_by_wad.setdefault(_wkey(wad_path), (os.path.abspath(wad_path), []))[1].append((wslot, data))
        elif self.map_bin is not None and self.map_bin[3] != self.map_bin[2]:
            map_wad, slot, _, new_bin = self.map_bin
            assert len(new_bin) == len(self.map_bin[2])
            try:
                aligned, lv, mode = self.chunks.aligned(new_bin, slot, f"Map{self.map_id}|bin", min_level=19)
                chunks_by_wad.setdefault(_wkey(map_wad), (map_wad, []))[1].append((slot, aligned))
            except ValueError as e:
                # The shared banks stay in their lent slots, unused: the game plays its own
                log.warning(f"[WADALIGN] Left out the map BIN's bank paths: {e}")

        champions = _wkey(str(self.champions_dir)) + os.sep
        # Global first (it hosts borrowed files), then the other hosts, champions last
        global_key = _wkey(self.global_wad)
        ordered = sorted(chunks_by_wad.values(), key=lambda pc: (
            0 if _wkey(pc[0]) == global_key else 2 if _wkey(pc[0]).startswith(champions) else 1, _wkey(pc[0])))
        wads: List[WadPatch] = []
        for src, chunks in ordered:
            self.check()
            head, toc = read_head_and_toc(src)
            digest = hashlib.sha256(head)
            digest.update(toc)
            wp = WadPatch(game=src, size=os.path.getsize(src), toc_sha256=digest.hexdigest())
            rows = sorted(chunks, key=lambda c: c[0]["off"])
            for (slot, _data), (after, _d) in zip(rows, rows[1:]):
                if slot["off"] + slot["csz"] > after["off"]:
                    raise AssertionError(f"{src}: two chunks overlap at {after['off']}")
            with open(src, "rb") as f:
                originals = []
                for slot, _data in rows:
                    f.seek(slot["off"])
                    originals.append(f.read(slot["csz"]))

            def checked(row) -> SlotPatch:
                (slot, data), orig = row
                if len(data) != slot["csz"] or xx3(data) != slot["ck"]:
                    raise AssertionError(f"{src}: chunk at {slot['off']} does not match its slot")
                if xx3(orig) != slot["ck"]:
                    raise ValueError(f"{src}: the slot at {slot['off']} does not hold the game's data")
                # A patched slot keeps the slot's checksum: only its shape tells it from the game's
                if orig == data or holds_patch(orig):
                    raise GameFilesPatched(f"{os.path.basename(src)} still holds a patch (slot at {slot['off']})")
                return SlotPatch(slot["off"], slot["csz"], data, content_digest(orig), content_digest(data), orig)
            pairs = zip(rows, originals)
            if len(rows) <= 1:
                wp.slots.extend(map(checked, pairs))
            else:
                # Tens of MB to hash twice: the hashes run outside the GIL
                workers = min(8, len(rows), max(2, (os.cpu_count() or 2) - 1))
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    wp.slots.extend(pool.map(checked, pairs))
            wads.append(wp)
        return Patch(wads=wads, skins=list(self.skins), final_dir=str(self.final_dir))


def build_patch(packages: List[Path], final_dir: Path, map_id: Optional[int],
                cache_dir: Optional[Path] = None) -> Optional[Patch]:
    """One patch placing every package that can be placed; None when none could."""
    builder = PatchBuilder(final_dir, map_id, cache_dir)
    for package in packages:
        builder.add(package)
    if not builder.skins:
        return None
    return builder.patch()


__all__ = [
    "GLOBAL_BORROW_SLOTS", "MAP_EVENTS_DONORS", "SHARED_BANK_DONORS",
    "GameFilesPatched", "NotASkin", "PackageError", "Patch", "PatchBuilder", "SlotPatch", "WadPatch",
    "build_patch", "read_package", "HEADER_SIZE", "ENTRY_SIZE",
]
