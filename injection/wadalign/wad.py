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
_MAX_SUBCHUNK_TOC_BYTES = 64 * 1024 * 1024
_MAX_SUBCHUNK_BYTES = 256 * 1024 * 1024
_SUBCHUNK = struct.Struct("<IIQ")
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


def _decompress_bounded(source, limit: int) -> bytes:
    # Don't allocate the whole declared budget when the actual stream is small.
    out = io.BytesIO()
    with _decompressor().stream_reader(source, read_across_frames=True, closefd=False) as reader:
        while True:
            block = reader.read(min(128 * 1024, limit - out.tell() + 1))
            if not block:
                return out.getvalue()
            if len(block) > limit - out.tell():
                raise ValueError("decompressed data exceeds limit")
            out.write(block)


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


def _parse_toc(toc: bytes, count: int, *, archive_size: Optional[int] = None) -> Toc:
    entries: Toc = {}
    if len(toc) < count * ENTRY_SIZE:
        raise struct.error("truncated table of contents")
    rows = _TOC_ENTRY.iter_unpack(memoryview(toc)[:count * ENTRY_SIZE])
    for i, (ph, off, csz, usz, type_byte, dup, _sub_lo, ck) in enumerate(rows):
        # A slice of a package WAD silently shortens a member that runs past EOF.
        if archive_size is not None and off + csz > archive_size:
            raise ValueError("WAD entry outside archive")
        entries[ph] = {"idx": i, "off": off, "csz": csz, "usz": usz, "ck": ck,
                       "type": type_byte & 0xF, "dup": dup}
    return entries


def wad_toc_data(data: bytes) -> Toc:
    """The table of contents of an archive held in memory."""
    if data[:2] != b"RW":
        raise ValueError("not a RW archive")
    n = struct.unpack_from("<I", data, 268)[0]
    return _parse_toc(data[HEADER_SIZE:HEADER_SIZE + n * ENTRY_SIZE], n, archive_size=len(data))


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


def subchunk_meta(head: bytes, raw_toc: bytes, idx: int) -> Tuple[int, int]:
    offset = idx * ENTRY_SIZE + 20
    kind, high, low = struct.unpack_from("<BBH", raw_toc, offset)
    first = low | (high << 16) if (head[2], head[3]) >= (3, 4) else low
    return first, kind >> 4


def _subchunks(chunk, table, first, count):
    pos = 0
    for i in range(first, first + count):
        stored, decoded, checksum = _SUBCHUNK.unpack_from(table, i * _SUBCHUNK.size)
        sub = chunk[pos:pos + stored]
        if len(sub) != stored or xx3(sub) != checksum:
            raise ValueError("subchunk data does not match SubChunkTOC")
        pos += stored
        yield sub, stored == decoded, decoded


def _has_subchunks(table, first, count):
    if first < 0 or count < 0:
        raise ValueError("invalid SubChunkTOC range")
    if not table or not count:
        return False
    if (first + count) * _SUBCHUNK.size > len(table):
        raise ValueError("invalid SubChunkTOC range")
    return True


def decompress_subchunks(chunk: bytes, first_index: int, count: int, subchunk_toc: Optional[bytes],
                         *, expected_size: Optional[int] = None) -> bytes:
    if expected_size is not None and expected_size < 0:
        raise ValueError("invalid WAD entry size")
    if not _has_subchunks(subchunk_toc, first_index, count):
        if expected_size is None:
            return decompress(chunk)
        data = _decompress_bounded(chunk, expected_size)
        if len(data) != expected_size:
            raise ValueError("decoded size does not match WAD entry")
        return data
    if expected_size is not None:
        rows = memoryview(subchunk_toc)[first_index * _SUBCHUNK.size:(first_index + count) * _SUBCHUNK.size]
        if sum(decoded for _, decoded, _ in _SUBCHUNK.iter_unpack(rows)) != expected_size:
            raise ValueError("SubChunkTOC decoded sizes do not match WAD entry")
    parts = []
    for sub, raw, decoded in _subchunks(chunk, subchunk_toc, first_index, count):
        if decoded > _MAX_SUBCHUNK_BYTES:
            raise ValueError("subchunk exceeds size limit")
        piece = sub if raw else _decompress_bounded(sub, decoded)
        if len(piece) != decoded:
            raise ValueError("subchunk decoded size mismatch")
        parts.append(piece)
    return b"".join(parts)


def decompress_subchunks_prefix(chunk: bytes, first_index: int, count: int,
                               subchunk_toc: Optional[bytes], n: int = 64) -> bytes:
    if n < 0:
        raise ValueError("negative prefix size")
    if n == 0:
        return b""
    if not _has_subchunks(subchunk_toc, first_index, count):
        return decompress_prefix(chunk, n)
    parts = []
    remaining = n
    for sub, raw, decoded in _subchunks(chunk, subchunk_toc, first_index, count):
        piece = sub[:remaining] if raw else decompress_prefix(sub, remaining)
        if decoded and not piece:
            raise ValueError("empty decoded subchunk")
        parts.append(piece)
        remaining -= len(piece)
        if remaining == 0:
            break
    return b"".join(parts)


def _without_client(name: str) -> str:
    return name[:-7] if name.lower().endswith(".client") else name


def _check_table_extent(entry, file_size):
    offset, stored = entry["off"], entry["csz"]
    if offset < 0 or stored < 0 or offset + stored > file_size:
        raise ValueError("SubChunkTOC outside archive")
    if entry["type"] == 0 and stored > _MAX_SUBCHUNK_TOC_BYTES:
        raise ValueError("SubChunkTOC exceeds size limit")


class _TableSlice:
    """Expose just one compressed table to the decoder without buffering it all."""

    def __init__(self, stream, size):
        self.stream = stream
        self.remaining = size

    def read(self, size):
        size = min(size, self.remaining)
        data = self.stream.read(size)
        if len(data) != size:
            raise ValueError("truncated SubChunkTOC")
        self.remaining -= size
        return data


def find_subchunk_toc_in_wad(wad_name: str, raw: bytes, toc: Toc) -> Optional[bytes]:
    for stem in dict.fromkeys((_without_client(wad_name), wad_name)):
        entry = toc.get(path_hash(f"{stem}.SubChunkTOC"))
        if entry is not None and entry["type"] in (0, 3):
            _check_table_extent(entry, len(raw))
            chunk = memoryview(raw)[entry["off"]:entry["off"] + entry["csz"]]
            return _decompress_bounded(chunk, _MAX_SUBCHUNK_TOC_BYTES) if entry["type"] == 3 else bytes(chunk)
    return None


_sibling_tables = OrderedDict()
_embedded_tables = OrderedDict()
_tables_lock = threading.Lock()
_MISSING = object()


def _cached_table(cache, key):
    with _tables_lock:
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        return _MISSING


def _store_table(cache, key, value):
    with _tables_lock:
        cache[key] = value
        cache.move_to_end(key)
        byte_count = sum(len(table) for table in cache.values() if table is not None)
        while len(cache) > 64 or byte_count > _MAX_SUBCHUNK_TOC_BYTES:
            _, oldest = cache.popitem(last=False)
            if oldest is not None:
                byte_count -= len(oldest)
    return value


def load_subchunk_toc(wad_path: str, final_dir: Optional[str] = None) -> Optional[bytes]:
    abs_wad = os.path.abspath(wad_path)
    base_path = _without_client(abs_wad)
    for suffix in (".SubChunkTOC", ".subchunktoc"):
        sibling = base_path + suffix
        if os.path.isfile(sibling):
            with open(sibling, "rb") as f:
                st = os.fstat(f.fileno())
                if st.st_size > _MAX_SUBCHUNK_TOC_BYTES:
                    raise ValueError("SubChunkTOC exceeds size limit")
                key = (os.path.normcase(sibling), st.st_mtime_ns, st.st_size)
                hit = _cached_table(_sibling_tables, key)
                if hit is not _MISSING:
                    return hit
                table = f.read(st.st_size + 1)
                if len(table) != st.st_size:
                    raise ValueError("SubChunkTOC size changed while reading")
                return _store_table(_sibling_tables, key, table)

    head, raw_toc = read_head_and_toc(abs_wad)
    h = hashlib.sha1(head)
    h.update(raw_toc)
    norm_final = os.path.normcase(os.path.abspath(final_dir)) if final_dir else ""
    key = (os.path.normcase(abs_wad), norm_final, h.digest())
    hit = _cached_table(_embedded_tables, key)
    if hit is not _MISSING:
        return hit
    toc = cached_toc(abs_wad)
    names = [_without_client(os.path.basename(abs_wad)) + ".SubChunkTOC"]
    if final_dir:
        try:
            rel = os.path.relpath(abs_wad, final_dir).replace(os.sep, "/")
        except ValueError:
            pass  # Paths on separate Windows drives have no relative path.
        else:
            name = _without_client(rel) + ".SubChunkTOC"
            names.extend((name, "data/final/" + name))
    result = None
    for name in names:
        entry = toc.get(path_hash(name))
        if entry is not None and entry["type"] in (0, 3):
            with open(abs_wad, "rb") as f:
                _check_table_extent(entry, os.fstat(f.fileno()).st_size)
                f.seek(entry["off"])
                source = _TableSlice(f, entry["csz"])
                if entry["type"] == 3:
                    result = _decompress_bounded(source, _MAX_SUBCHUNK_TOC_BYTES)
                else:
                    result = source.read(entry["csz"])
            break
    return _store_table(_embedded_tables, key, result)


def _entry_subchunks(wad_path, entry, final_dir):
    table = load_subchunk_toc(wad_path, final_dir)
    if table is None:
        return 0, 0, None
    first, count = subchunk_meta(*read_head_and_toc(wad_path), entry["idx"])
    return first, count, table


def read_wad_entry(wad_path: str, e: dict, chunk: bytes, final_dir: Optional[str] = None) -> bytes:
    if e["type"] == 0:
        return chunk
    if e["type"] == 3:
        return decompress(chunk)
    if e["type"] == 4:
        return decompress_subchunks(chunk, *_entry_subchunks(wad_path, e, final_dir),
                                   expected_size=e.get("usz"))
    raise ValueError(f"unsupported WAD entry type {e['type']}")


def read_wad_entry_prefix(wad_path: str, e: dict, chunk: bytes, n: int = 64,
                          final_dir: Optional[str] = None) -> bytes:
    if e["type"] == 0:
        return chunk[:n]
    if e["type"] == 3:
        return decompress_prefix(chunk, n)
    if e["type"] == 4:
        return decompress_subchunks_prefix(chunk, *_entry_subchunks(wad_path, e, final_dir), n)
    raise ValueError(f"unsupported WAD entry type {e['type']}")
