#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WAD v3 archive helpers, from WadAlign's tools/align_wad.py.

An archive is a 272-byte header, then its table of contents: 32 bytes per
entry (path hash u64, data offset u32, compressed size u32, uncompressed size
u32, type and flags, then the XXH3_64 checksum of the stored bytes).
"""

from __future__ import annotations

import hashlib
import io
import os
import struct
import threading
from typing import Dict, Tuple

import xxhash
import zstandard

from .xxh3_align import _tail_plan

HEADER_SIZE = 272
ENTRY_SIZE = 32
SKIP_MAGIC = 0x184D2A50

Toc = Dict[int, dict]


def xx3(b: bytes) -> int:
    return xxhash.xxh3_64_intdigest(b)


def path_hash(path: str) -> int:
    """The archive's key for a game path: XXH64 of the lowercased path."""
    return xxhash.xxh64_intdigest(path.lower().encode())


def decompress(buf: bytes) -> bytes:
    return zstandard.ZstdDecompressor().stream_reader(
        io.BytesIO(buf), read_across_frames=True
    ).read()


def holds_patch(chunk: bytes) -> bool:
    """Whether a stored zstd chunk is one a patch wrote: a zstd frame followed by
    the skippable frame that carries the alignment. The game's own chunks are
    one zstd frame and nothing after it."""
    try:
        dobj = zstandard.ZstdDecompressor().decompressobj()
        dobj.decompress(chunk)
        rest = dobj.unused_data
    except zstandard.ZstdError:
        return False
    if len(rest) < 8:
        return False
    magic = struct.unpack_from("<I", rest, 0)[0]
    return 0x184D2A50 <= magic <= 0x184D2A5F


def make_frame(data: bytes, level: int = 3) -> bytes:
    return zstandard.ZstdCompressor(
        level=level, write_content_size=True, write_checksum=False
    ).compress(data)


def det_filler(key: str, n: int) -> bytes:
    """Reproducible filler: SHA-256 counter stream, so builds are bit-stable."""
    out = bytearray()
    i = 0
    while len(out) < n:
        out += hashlib.sha256(f"{key}|{i}".encode()).digest()
        i += 1
    return bytes(out[:n])


def prefix_budget(csz: int) -> int:
    """Longest prefix (frame + skippable header) the solver can still place its window after.

    This is tighter than `csz - 8`: the 32 solved bytes must land after the prefix,
    either in the last partial block (tail) or in the last full block (block).
    """
    if csz <= 240:
        return 0
    nb_blocks = (csz - 1) // 1024
    last_start = nb_blocks * 1024
    # The longest prefix with a tail plan. A longer prefix only moves the window
    # later, so the prefixes with a plan are 1..n: binary search.
    tail = 0
    if _tail_plan(csz, last_start, 1) is not None:
        lo, hi = 1, csz
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _tail_plan(csz, last_start, mid) is not None:
                lo = mid
            else:
                hi = mid - 1
        tail = lo
    block = 0
    if nb_blocks >= 1:
        base = (nb_blocks - 1) * 1024
        # Window stripes are (s0, s0 + 1) with s0 even and <= 14; the second one
        # must end before XXH3's final 64-byte stripe, which is read unsolved.
        s0 = min(14, (csz - base - 80) // 64 - 1)
        s0 -= s0 % 2
        if s0 >= 0:
            block = base + s0 * 64
    last32 = csz - 32 if (csz - 1) % 64 >= 31 else 0
    return max(tail, block, last32)


def _parse_toc(toc: bytes, count: int) -> Toc:
    entries: Toc = {}
    for i in range(count):
        o = i * ENTRY_SIZE
        ph, off, csz, usz = struct.unpack_from("<QIII", toc, o)
        entries[ph] = dict(idx=i, off=off, csz=csz, usz=usz,
                           ck=struct.unpack_from("<Q", toc, o + 24)[0],
                           type=toc[o + 20] & 0xF, dup=toc[o + 21])
    return entries


def wad_toc_data(data: bytes) -> Toc:
    """The table of contents of an archive held in memory."""
    if data[:2] != b"RW":
        raise ValueError("not a RW archive")
    n = struct.unpack_from("<I", data, 268)[0]
    return _parse_toc(data[HEADER_SIZE:HEADER_SIZE + n * ENTRY_SIZE], n)


def read_head_and_toc(path: str) -> Tuple[bytes, bytes]:
    """The archive's header and raw table of contents, as stored."""
    with open(path, "rb") as f:
        head = f.read(HEADER_SIZE)
        if head[:2] != b"RW":
            raise ValueError(f"{path}: not a RW archive")
        n = struct.unpack_from("<I", head, 268)[0]
        toc = f.read(n * ENTRY_SIZE)
    if len(toc) != n * ENTRY_SIZE:
        raise ValueError(f"{path}: truncated table of contents")
    return head, toc


def wad_toc_file(path: str) -> Tuple[bytes, Toc]:
    head, toc = read_head_and_toc(path)
    return head, _parse_toc(toc, struct.unpack_from("<I", head, 268)[0])


_toc_cache: Dict[str, Tuple[bytes, Toc]] = {}
_toc_cache_lock = threading.Lock()


def cached_toc(path: str) -> Toc:
    """wad_toc_file's table, parsed again only when its bytes change.

    Global.wad.client's table holds ~68,000 entries: parsing it is most of a
    build's time, and it only changes with a game update. Reading and hashing
    its 2 MB is cheap; a patch never changes a table, so the key is the table
    itself rather than the file's time, which applying a patch changes.
    """
    key = os.path.normcase(os.path.abspath(path))
    head, raw = read_head_and_toc(path)
    stamp = hashlib.sha1(head + raw).digest()
    with _toc_cache_lock:
        hit = _toc_cache.get(key)
        if hit and hit[0] == stamp:
            return hit[1]
    toc = _parse_toc(raw, struct.unpack_from("<I", head, 268)[0])
    with _toc_cache_lock:
        _toc_cache[key] = (stamp, toc)
    return toc
