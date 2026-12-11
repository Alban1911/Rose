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
from collections import OrderedDict
from typing import Optional, Dict, Tuple

import xxhash
import zstandard

from .xxh3_align import _tail_plan

HEADER_SIZE = 272
_TOC_ENTRY = struct.Struct("<QIIIBBHQ")
ENTRY_SIZE = _TOC_ENTRY.size
_ZSTD_TLS = threading.local()
SKIP_MAGIC = 0x184D2A50

Toc = Dict[int, dict]


def xx3(b: bytes) -> int:
    return xxhash.xxh3_64_intdigest(b)


# The seed of content_digest: any value, kept for good (records name bytes by it)
_DIGEST_SEED = 0x526F7365


def content_digest(data: bytes) -> str:
    """What tells a slot's bytes from any others: a seeded XXH3_128, in hex.

    A slot's original and patched bytes have the same XXH3_64 by design (the
    slot's checksum, which the patch is aligned to): this one differs. It is
    what the applied patch's record keeps of each slot, where it kept a
    SHA-256: over a patch of tens of MB, read several times at the threshold,
    it is an order of magnitude faster."""
    return xxhash.xxh3_128(data, seed=_DIGEST_SEED).hexdigest()


def path_hash(path: str) -> int:
    """The archive's key for a game path: XXH64 of the lowercased path."""
    return xxhash.xxh64_intdigest(path.lower().encode())


def _decompressor() -> zstandard.ZstdDecompressor:
    if not hasattr(_ZSTD_TLS, "decoder"):
        _ZSTD_TLS.decoder = zstandard.ZstdDecompressor()
    return _ZSTD_TLS.decoder


def decompress(buf: bytes) -> bytes:
    with _decompressor().stream_reader(io.BytesIO(buf), read_across_frames=True) as reader:
        return reader.read()



def decompress_prefix(buf: bytes, n: int = 4) -> bytes:
    try:
        with _decompressor().stream_reader(io.BytesIO(buf), read_across_frames=True) as reader:
            return reader.read(n)
    except zstandard.ZstdError:
        return b""


_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


def zstd_frame_end(chunk: bytes) -> Optional[int]:
    """Where the zstd frame *chunk* starts with ends, or None when it does not
    start with a whole one. Nothing is decompressed: the frame's header says
    how long it is, then each block's does (RFC 8878, 3.1.1)."""
    n = len(chunk)
    if n < 6 or chunk[:4] != _ZSTD_MAGIC:
        return None
    descriptor = chunk[4]
    if descriptor & 0x08:  # the reserved bit
        return None
    single_segment = descriptor & 0x20
    at = 5 + (0 if single_segment else 1) + (0, 1, 2, 4)[descriptor & 3]
    at += (1 if single_segment else 0, 2, 4, 8)[descriptor >> 6]
    while True:
        if at + 3 > n:
            return None
        header = chunk[at] | chunk[at + 1] << 8 | chunk[at + 2] << 16
        kind = header >> 1 & 3
        if kind == 3:  # reserved
            return None
        at += 3 + (1 if kind == 1 else header >> 3)  # a repeated byte is stored once
        if header & 1:  # the last block
            break
    if descriptor & 0x04:  # the content's checksum
        at += 4
    return at if at <= n else None


def holds_patch(chunk: bytes) -> bool:
    """Whether a stored zstd chunk is one a patch wrote: a zstd frame followed by
    the skippable frame that carries the alignment. The game's own chunks are
    one zstd frame and nothing after it."""
    end = zstd_frame_end(chunk)
    if end is None or len(chunk) - end < 8:
        return False
    magic = struct.unpack_from("<I", chunk, end)[0]
    return 0x184D2A50 <= magic <= 0x184D2A5F


def _compressor(level: int, size_hint: Optional[int]) -> zstandard.ZstdCompressor:
    if size_hint is None:
        if not hasattr(_ZSTD_TLS, "encoders"):
            _ZSTD_TLS.encoders = {}
        cache = _ZSTD_TLS.encoders
        if level not in cache:
            cache[level] = zstandard.ZstdCompressor(level=level, write_content_size=True, write_checksum=False)
        return cache[level]

    if not hasattr(_ZSTD_TLS, "sized_encoders"):
        _ZSTD_TLS.sized_encoders = OrderedDict()
    cache = _ZSTD_TLS.sized_encoders
    size = max(128 * 1024, size_hint)
    key = (level, size)
    if key not in cache:
        params = zstandard.ZstdCompressionParameters.from_level(
            level, source_size=size, write_content_size=1, write_checksum=0)
        cache[key] = zstandard.ZstdCompressor(compression_params=params)
        if len(cache) > 32:
            cache.popitem(last=False)
    cache.move_to_end(key)
    return cache[key]


def make_frame(data: bytes, level: int = 3, size_hint: Optional[int] = None) -> bytes:
    """Compress data with the Zstd parameters for the optional source size."""
    return _compressor(level, size_hint).compress(data)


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
    Below 240 bytes the solver writes a disjoint 16-byte window instead.
    """
    if csz <= 240:
        if 129 <= csz <= 240:
            return ((csz - 32) // 16) * 16
        if csz == 32 or 48 <= csz <= 128:
            return csz - 16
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
    if len(toc) < count * ENTRY_SIZE:
        raise struct.error("truncated table of contents")
    rows = _TOC_ENTRY.iter_unpack(memoryview(toc)[:count * ENTRY_SIZE])
    for i, (ph, off, csz, usz, type_byte, dup, _sub_lo, ck) in enumerate(rows):
        entries[ph] = {"idx": i, "off": off, "csz": csz, "usz": usz, "ck": ck,
                       "type": type_byte & 0xF, "dup": dup}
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
        return head_and_toc_of(f, path)


def head_and_toc_of(f, name: str) -> Tuple[bytes, bytes]:
    """read_head_and_toc of an archive that is already open (*name* for errors)."""
    f.seek(0)
    head = f.read(HEADER_SIZE)
    if head[:2] != b"RW":
        raise ValueError(f"{name}: not a RW archive")
    n = struct.unpack_from("<I", head, 268)[0]
    toc = f.read(n * ENTRY_SIZE)
    if len(toc) != n * ENTRY_SIZE:
        raise ValueError(f"{name}: truncated table of contents")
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
    h = hashlib.sha1(head)
    h.update(raw)
    stamp = h.digest()
    with _toc_cache_lock:
        hit = _toc_cache.get(key)
        if hit and hit[0] == stamp:
            return hit[1]
    toc = _parse_toc(raw, struct.unpack_from("<I", head, 268)[0])
    with _toc_cache_lock:
        _toc_cache[key] = (stamp, toc)
    return toc

