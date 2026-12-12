"""Closed-form suffix solver for XXH3_64 (unseeded, lengths from 32 bytes).

Given a byte prefix, a target total length, and a target 64-bit xxh3_64 digest,
computes a suffix (e.g., inside a zstd skippable frame) such that:
    xxhash.xxh3_64_intdigest(prefix + suffix) == target_hash

Five closed-form constructions are used, chosen from the chunk length:

* small (total_len == 32, or 48 <= total_len <= 128):
    The final 16 bytes, which no other round group reads, are solved directly.

* mid   (129 <= total_len <= 240):
    A disjoint 16-byte round window is solved, through the mid-size
    construction's avalanche when it sits in the first eight rounds.

* tail  (total_len - last_start >= 192):
    The four lane words at the start of the last partial block are solved
    directly. Nothing follows them but additive stripe updates, so no
    scramble has to be undone.

* block (shorter tail, at least one full 1024-byte block):
    The same four lane words are placed in the last full block, two stripes
    apart, and the solution is pushed through that block's scramble by
    inverting it. Needed when the final 64-byte stripe would otherwise
    overlap the solved window.

The tail, block and last32 constructions rewrite exactly 32 bytes, small and
mid 16. Every construction leaves the caller's prefix untouched: the prefix
must end before the solved window.
"""
import argparse
import os
import struct

import numpy as np
import xxhash

M64 = 0xFFFFFFFFFFFFFFFF
PRIME32_1 = 0x9E3779B1
PRIME32_2 = 0x85EBCA77
PRIME32_3 = 0xC2B2AE3D
PRIME64_1 = 0x9E3779B185EBCA87
PRIME64_2 = 0xC2B2AE3D27D4EB4F
PRIME64_3 = 0x165667B19E3779F9
PRIME64_4 = 0x85EBCA77C2B2AE63
PRIME64_5 = 0x27D4EB2F165667C5

AVALANCHE_PRIME = 0x165667919E3779F9
INV_AVALANCHE_PRIME = pow(AVALANCHE_PRIME, -1, 1 << 64)
INV_PRIME32_1 = pow(PRIME32_1, -1, 1 << 64)

XXH3_K_SECRET = bytes([
    0xB8, 0xFE, 0x6C, 0x39, 0x23, 0xA4, 0x4B, 0xBE, 0x7C, 0x01, 0x81, 0x2C, 0xF7, 0x21, 0xAD, 0x1C,
    0xDE, 0xD4, 0x6D, 0xE9, 0x83, 0x90, 0x97, 0xDB, 0x72, 0x40, 0xA4, 0xA4, 0xB7, 0xB3, 0x67, 0x1F,
    0xCB, 0x79, 0xE6, 0x4E, 0xCC, 0xC0, 0xE5, 0x78, 0x82, 0x5A, 0xD0, 0x7D, 0xCC, 0xFF, 0x72, 0x21,
    0xB8, 0x08, 0x46, 0x74, 0xF7, 0x43, 0x24, 0x8E, 0xE0, 0x35, 0x90, 0xE6, 0x81, 0x3A, 0x26, 0x4C,
    0x3C, 0x28, 0x52, 0xBB, 0x91, 0xC3, 0x00, 0xCB, 0x88, 0xD0, 0x65, 0x8B, 0x1B, 0x53, 0x2E, 0xA3,
    0x71, 0x64, 0x48, 0x97, 0xA2, 0x0D, 0xF9, 0x4E, 0x38, 0x19, 0xEF, 0x46, 0xA9, 0xDE, 0xAC, 0xD8,
    0xA8, 0xFA, 0x76, 0x3F, 0xE3, 0x9C, 0x34, 0x3F, 0xF9, 0xDC, 0xBB, 0xC7, 0xC7, 0x0B, 0x4F, 0x1D,
    0x8A, 0x51, 0xE0, 0x4B, 0xCD, 0xB4, 0x59, 0x31, 0xC8, 0x9F, 0x7E, 0xC9, 0xD9, 0x78, 0x73, 0x64,
    0xEA, 0xC5, 0xAC, 0x83, 0x34, 0xD3, 0xEB, 0xC3, 0xC5, 0x81, 0xA0, 0xFF, 0xFA, 0x13, 0x63, 0xEB,
    0x17, 0x0D, 0xDD, 0x51, 0xB7, 0xF0, 0xDA, 0x49, 0xD3, 0x16, 0x55, 0x26, 0x29, 0xD4, 0x68, 0x9E,
    0x2B, 0x16, 0xBE, 0x58, 0x7D, 0x47, 0xA1, 0xFC, 0x8F, 0xF8, 0xB8, 0xD1, 0x7A, 0xD0, 0x31, 0xCE,
    0x45, 0xCB, 0x3A, 0x8F, 0x95, 0x16, 0x04, 0x28, 0xAF, 0xD7, 0xFB, 0xCA, 0xBB, 0x4B, 0x40, 0x7E,
])


def _acc_512(acc: list[int], data: bytes | bytearray | memoryview, sec: bytes, start_lane: int = 0) -> None:
    for i in range(start_lane, 8):
        dv = struct.unpack_from("<Q", data, i * 8)[0]
        sk = struct.unpack_from("<Q", sec, i * 8)[0]
        dk = dv ^ sk
        acc[i ^ 1] = (acc[i ^ 1] + dv) & M64
        acc[i] = (acc[i] + (dk & 0xFFFFFFFF) * (dk >> 32)) & M64


# The keys of the 16 stripes of a block, lane by lane: stripe s uses the secret from byte 8*s
_STRIPE_KEYS = np.array([struct.unpack_from("<8Q", XXH3_K_SECRET, s * 8) for s in range(16)], dtype=np.uint64)
_LOW32 = np.uint64(0xFFFFFFFF)
_SHIFT32 = np.uint64(32)
_SWAP = [1, 0, 3, 2, 5, 4, 7, 6]


_BLOCK_BATCH = 256  # 256 KiB of blocks per numpy pass


def _iter_block_sums(buf: bytes | bytearray, first: int, last: int):
    """What the 16 stripes of each full block in [first, last) add to the 8 lanes.

    Within a block the stripes only add to the accumulator (the scramble comes
    at the block's end), so all of them are summed at once, with numpy's
    wrapping 64-bit arithmetic: what _acc_512 does, stripe by stripe. Blocks
    are walked in batches, so a large buffer never makes one huge temporary.
    """
    if last <= first:
        return
    mv = memoryview(buf)
    for start in range(first, last, _BLOCK_BATCH):
        stop = min(start + _BLOCK_BATCH, last)
        data = np.frombuffer(mv[start * 1024:stop * 1024], dtype="<u8").reshape(stop - start, 16, 8)
        dk = data ^ _STRIPE_KEYS
        products = ((dk & _LOW32) * (dk >> _SHIFT32)).sum(axis=1, dtype=np.uint64)
        plain = data.sum(axis=1, dtype=np.uint64)[:, _SWAP]
        yield from (products + plain).tolist()


def _block_sums(buf: bytes | bytearray, first: int, last: int) -> list[list[int]]:
    """All of _iter_block_sums, as a list."""
    return list(_iter_block_sums(buf, first, last))


def _accumulate_blocks(acc: list[int], buf: bytes | bytearray, first: int, last: int) -> None:
    """Run the full blocks [first, last) through *acc*: their stripes, then the scramble."""
    keys = struct.unpack_from("<8Q", XXH3_K_SECRET, 128)
    for sums in _iter_block_sums(buf, first, last):
        for i in range(8):
            x = (acc[i] + sums[i]) & M64
            x ^= x >> 47
            acc[i] = ((x ^ keys[i]) * PRIME32_1) & M64


def _scramble(acc: list[int], sec: bytes) -> None:
    for i in range(8):
        sk = struct.unpack_from("<Q", sec, i * 8)[0]
        acc[i] ^= acc[i] >> 47
        acc[i] ^= sk
        acc[i] = (acc[i] * PRIME32_1) & M64


def _scramble_lane(x: int, sk: int) -> int:
    x ^= x >> 47
    x ^= sk
    return (x * PRIME32_1) & M64


def _inv_scramble_lane(x: int, sk: int) -> int:
    x = (x * INV_PRIME32_1) & M64
    x ^= sk
    return x ^ (x >> 47)


def _inv_avalanche(out: int) -> int:
    h2 = out ^ (out >> 32)
    h1 = (h2 * INV_AVALANCHE_PRIME) & M64
    return h1 ^ (h1 >> 37)


def _acc_init() -> list[int]:
    return [
        PRIME32_3, PRIME64_1, PRIME64_2, PRIME64_3,
        PRIME64_4, PRIME32_2, PRIME64_5, PRIME32_1,
    ]


def _target_mix(target_hash: int, total_len: int, acc: list[int]) -> int:
    """Value the (acc[0], acc[1]) merge term must produce, given the others."""
    target_res = _inv_avalanche(target_hash)
    other_mix = (total_len * PRIME64_1) & M64
    for i in range(1, 4):
        s0, s1 = struct.unpack_from("<QQ", XXH3_K_SECRET, 11 + i * 16)
        prod = (acc[2 * i] ^ s0) * (acc[2 * i + 1] ^ s1)
        other_mix = (other_mix + ((prod & M64) ^ (prod >> 64))) & M64
    return (target_res - other_mix) & M64


def _write_window(
    buf: bytearray,
    off_a: int,
    off_b: int,
    delta0: int,
    delta1: int,
    k0_a: int,
    k1_a: int,
    k0_b: int,
    k1_b: int,
) -> None:
    """Write the four lane words that add `delta0` to acc[0] and `delta1` to acc[1].

    Every word is built so that XOR with its lane key zeroes one 32-bit half,
    making the 32x32 product term vanish. The two halves of each delta are then
    carried by words in stripes `a` and `b`, whose keys differ.
    """
    t0 = (delta0 - (k1_a & 0xFFFFFFFF) - ((k1_b >> 32) << 32)) & M64
    d1_a = ((t0 >> 32) << 32) | (k1_a & 0xFFFFFFFF)
    d1_b = (k1_b & 0xFFFFFFFF00000000) | (t0 & 0xFFFFFFFF)

    t1 = (delta1 - (k0_a & 0xFFFFFFFF) - ((k0_b >> 32) << 32)) & M64
    d0_a = ((t1 >> 32) << 32) | (k0_a & 0xFFFFFFFF)
    d0_b = (k0_b & 0xFFFFFFFF00000000) | (t1 & 0xFFFFFFFF)

    struct.pack_into("<QQ", buf, off_a, d0_a, d1_a)
    struct.pack_into("<QQ", buf, off_b, d0_b, d1_b)


def _tail_plan(total_len: int, last_start: int, prefix_len: int) -> tuple[int, int] | None:
    """Pick two consecutive stripes in the last partial block, after the prefix."""
    nb_stripes = ((total_len - 1) - last_start) // 64
    s0 = max(0, (prefix_len - last_start + 63) // 64)
    s1 = s0 + 1
    if s1 >= nb_stripes:
        return None
    if last_start + s1 * 64 + 16 > total_len - 64:
        return None
    return s0, s1


def _solve_tail(
    acc: list[int],
    buf: bytearray,
    total_len: int,
    target_hash: int,
    nb_blocks: int,
    last_start: int,
    plan: tuple[int, int],
) -> None:
    s0, s1 = plan
    _accumulate_blocks(acc, buf, 0, nb_blocks)

    mv = memoryview(buf)
    nb_stripes = ((total_len - 1) - last_start) // 64
    for s in range(nb_stripes):
        # Lanes 0 and 1 of the chosen stripes are solved directly below.
        start_lane = 2 if s in (s0, s1) else 0
        _acc_512(
            acc,
            mv[last_start + s * 64: last_start + (s + 1) * 64],
            XXH3_K_SECRET[s * 8: s * 8 + 64],
            start_lane=start_lane,
        )
    _acc_512(acc, mv[total_len - 64: total_len], XXH3_K_SECRET[121:185])

    target_mix0 = _target_mix(target_hash, total_len, acc)
    k0, k1 = struct.unpack_from("<QQ", XXH3_K_SECRET, 11)
    want_acc0 = target_mix0 ^ k0
    want_acc1 = 1 ^ k1
    want_d0 = (want_acc0 - acc[0]) & M64
    want_d1 = (want_acc1 - acc[1]) & M64

    k0_a, k1_a = struct.unpack_from("<QQ", XXH3_K_SECRET, 8 * s0)
    k0_b, k1_b = struct.unpack_from("<QQ", XXH3_K_SECRET, 8 * s1)
    _write_window(
        buf,
        last_start + s0 * 64,
        last_start + s1 * 64,
        want_d0,
        want_d1,
        k0_a,
        k1_a,
        k0_b,
        k1_b,
    )


def _solve_block(
    acc: list[int],
    buf: bytearray,
    total_len: int,
    target_hash: int,
    nb_blocks: int,
    last_start: int,
    prefix_len: int,
) -> None:
    # Pick two consecutive stripes in the last full block that start after the prefix.
    base = (nb_blocks - 1) * 1024
    s0 = 0
    while base + s0 * 64 < prefix_len:
        s0 += 2
    if s0 + 1 >= 16:
        raise ValueError("prefix reaches too far into the last full block to solve")
    s1 = s0 + 1

    _accumulate_blocks(acc, buf, 0, nb_blocks - 1)
    mv = memoryview(buf)
    bb = (nb_blocks - 1) * 1024
    for s in range(16):
        _acc_512(
            acc,
            mv[bb + s * 64: bb + (s + 1) * 64],
            XXH3_K_SECRET[s * 8: s * 8 + 64],
            start_lane=2 if s in (s0, s1) else 0,
        )
    pre: list[int] | None = acc[:]
    _scramble(acc, XXH3_K_SECRET[128:192])

    nb_stripes = ((total_len - 1) - last_start) // 64
    for s in range(nb_stripes):
        _acc_512(
            acc,
            mv[last_start + s * 64: last_start + (s + 1) * 64],
            XXH3_K_SECRET[s * 8: s * 8 + 64],
        )
    _acc_512(acc, mv[total_len - 64: total_len], XXH3_K_SECRET[121:185])

    target_mix0 = _target_mix(target_hash, total_len, acc)
    k0, k1 = struct.unpack_from("<QQ", XXH3_K_SECRET, 11)
    want_acc0 = target_mix0 ^ k0
    want_acc1 = 1 ^ k1

    # The reference `acc` excludes the window. Move the wanted values back
    # through the partially added partial block, then through the scramble.
    sk0 = struct.unpack_from("<Q", XXH3_K_SECRET, 128)[0]
    sk1 = struct.unpack_from("<Q", XXH3_K_SECRET, 136)[0]
    d0 = (want_acc0 - acc[0]) & M64
    d1 = (want_acc1 - acc[1]) & M64
    assert pre is not None
    pre0 = _inv_scramble_lane((_scramble_lane(pre[0], sk0) + d0) & M64, sk0)
    pre1 = _inv_scramble_lane((_scramble_lane(pre[1], sk1) + d1) & M64, sk1)
    delta0 = (pre0 - pre[0]) & M64
    delta1 = (pre1 - pre[1]) & M64

    k0_a, k1_a = struct.unpack_from("<QQ", XXH3_K_SECRET, 8 * s0)
    k0_b, k1_b = struct.unpack_from("<QQ", XXH3_K_SECRET, 8 * s1)
    _write_window(
        buf, base + s0 * 64, base + s1 * 64, delta0, delta1, k0_a, k1_a, k0_b, k1_b
    )


def _mul128_fold64(a: int, b: int) -> int:
    p = a * b
    return (p & M64) ^ (p >> 64)


def _last32_ok(total_len: int, prefix_len: int) -> bool:
    """True when the final 32 bytes don't overlap the last regular stripe."""
    return (total_len - 1) % 64 >= 31 and prefix_len <= total_len - 32


def _block_ok(total_len: int, nb_blocks: int, prefix_len: int) -> bool:
    if nb_blocks < 1:
        return False
    base = (nb_blocks - 1) * 1024
    s0 = 0
    while base + s0 * 64 < prefix_len:
        s0 += 2
    return s0 + 1 < 16 and base + (s0 + 1) * 64 + 16 <= total_len - 64


def _solve_last32(
    acc: list[int],
    buf: bytearray,
    total_len: int,
    target_hash: int,
    nb_blocks: int,
    last_start: int,
) -> None:
    """Solve the final 32 bytes (lanes 4..7 of the overlapping end stripe)."""
    _accumulate_blocks(acc, buf, 0, nb_blocks)

    mv = memoryview(buf)
    nb_stripes = ((total_len - 1) - last_start) // 64
    for s in range(nb_stripes):
        _acc_512(acc, mv[last_start + s * 64: last_start + (s + 1) * 64], XXH3_K_SECRET[s * 8: s * 8 + 64])

    off = total_len - 64
    sec = XXH3_K_SECRET[121:185]
    for i in range(4):
        dv = struct.unpack_from("<Q", buf, off + i * 8)[0]
        sk = struct.unpack_from("<Q", sec, i * 8)[0]
        dk = dv ^ sk
        acc[i ^ 1] = (acc[i ^ 1] + dv) & M64
        acc[i] = (acc[i] + (dk & 0xFFFFFFFF) * (dk >> 32)) & M64

    k0, k1, k2, k3, k4, k5, k6, k7 = struct.unpack_from("<8Q", XXH3_K_SECRET, 11)
    head_mix = (_mul128_fold64(acc[0] ^ k0, acc[1] ^ k1) + _mul128_fold64(acc[2] ^ k2, acc[3] ^ k3)) & M64
    want_sum = (_inv_avalanche(target_hash) - (total_len * PRIME64_1)) & M64
    want_45_67 = (want_sum - head_mix) & M64

    sk4, sk5, sk6, sk7 = struct.unpack_from("<4Q", sec, 32)
    dv4 = ((1 ^ k5) - acc[5]) & M64
    dv6 = (((1 << 32) ^ k7) - acc[7]) & M64

    d4 = dv4 ^ sk4
    d6 = dv6 ^ sk6
    sk5_lo = sk5 & 0xFFFFFFFF
    sk7_lo = sk7 & 0xFFFFFFFF
    acc4_base = (acc[4] + sk5_lo + (d4 & 0xFFFFFFFF) * (d4 >> 32)) & M64
    acc6_base = (acc[6] + sk7_lo + (d6 & 0xFFFFFFFF) * (d6 >> 32)) & M64

    x6_lo = (acc6_base ^ k6) & 0xFFFFFFFF
    m45_lo = (acc4_base ^ k4) & 0xFFFFFFFF
    want_m67_lo = (want_45_67 - m45_lo) & 0xFFFFFFFF
    dv7_hi = ((want_m67_lo ^ (k6 >> 32)) - (acc6_base >> 32)) & 0xFFFFFFFF
    mix67 = (x6_lo << 32) | want_m67_lo

    want_m45 = (want_45_67 - mix67) & M64
    want_acc4_hi = (want_m45 ^ k4) >> 32
    dv5_hi = (want_acc4_hi - (acc4_base >> 32)) & 0xFFFFFFFF

    dv5 = (dv5_hi << 32) | sk5_lo
    dv7 = (dv7_hi << 32) | sk7_lo
    struct.pack_into("<4Q", buf, off + 32, dv4, dv5, dv6, dv7)


def _avalanche(h: int) -> int:
    h ^= h >> 37
    h = (h * AVALANCHE_PRIME) & M64
    return h ^ (h >> 32)


def _mix16(buf: bytes | bytearray | memoryview, off: int, sec_off: int) -> int:
    d0, d1 = struct.unpack_from("<QQ", buf, off)
    k0, k1 = struct.unpack_from("<QQ", XXH3_K_SECRET, sec_off)
    return _mul128_fold64(d0 ^ k0, d1 ^ k1)


def _solve_small(buf: bytearray, total_len: int, target_hash: int) -> None:
    """Solve the disjoint final 16 bytes for total_len == 32 or 48 <= total_len <= 128."""
    acc = (total_len * PRIME64_1) & M64
    if total_len > 32:
        if total_len > 64:
            if total_len > 96:
                acc = (acc + _mix16(buf, 48, 96) + _mix16(buf, total_len - 64, 112)) & M64
            acc = (acc + _mix16(buf, 32, 64) + _mix16(buf, total_len - 48, 80)) & M64
        acc = (acc + _mix16(buf, 16, 32) + _mix16(buf, total_len - 32, 48)) & M64
    acc = (acc + _mix16(buf, 0, 0)) & M64
    want = (_inv_avalanche(target_hash) - acc) & M64
    k0, k1 = struct.unpack_from("<QQ", XXH3_K_SECRET, 16)
    struct.pack_into("<QQ", buf, total_len - 16, want ^ k0, 1 ^ k1)


def _solve_mid(buf: bytearray, total_len: int, target_hash: int) -> None:
    """Solve a disjoint 16-byte round window for 129 <= total_len <= 240."""
    nb = total_len // 16
    slot_i = (total_len - 32) // 16
    if slot_i >= 8:
        acc = (total_len * PRIME64_1) & M64
        for i in range(8):
            acc = (acc + _mix16(buf, 16 * i, 16 * i)) & M64
        acc = _avalanche(acc)
        for i in range(8, nb):
            if i != slot_i:
                acc = (acc + _mix16(buf, 16 * i, 16 * (i - 8) + 3)) & M64
        acc = (acc + _mix16(buf, total_len - 16, 119)) & M64
        want = (_inv_avalanche(target_hash) - acc) & M64
        k0, k1 = struct.unpack_from("<QQ", XXH3_K_SECRET, 16 * (slot_i - 8) + 3)
        struct.pack_into("<QQ", buf, 16 * slot_i, want ^ k0, 1 ^ k1)
    else:
        tail_sum = 0
        for i in range(8, nb):
            tail_sum = (tail_sum + _mix16(buf, 16 * i, 16 * (i - 8) + 3)) & M64
        tail_sum = (tail_sum + _mix16(buf, total_len - 16, 119)) & M64
        want_mid = _inv_avalanche((_inv_avalanche(target_hash) - tail_sum) & M64)
        head_sum = (total_len * PRIME64_1) & M64
        for i in range(8):
            if i != slot_i:
                head_sum = (head_sum + _mix16(buf, 16 * i, 16 * i)) & M64
        want = (want_mid - head_sum) & M64
        k0, k1 = struct.unpack_from("<QQ", XXH3_K_SECRET, 16 * slot_i)
        struct.pack_into("<QQ", buf, 16 * slot_i, want ^ k0, 1 ^ k1)


def choose_construction(prefix_len: int, total_len: int) -> str | None:
    """Return "small", "mid", "tail", "block", "last32", or None for an unusable length."""
    if total_len > 240:
        nb_blocks = (total_len - 1) // 1024
        last_start = nb_blocks * 1024
        if _tail_plan(total_len, last_start, prefix_len) is not None:
            return "tail"
        if _block_ok(total_len, nb_blocks, prefix_len):
            return "block"
        if _last32_ok(total_len, prefix_len):
            return "last32"
        return None
    if 129 <= total_len <= 240:
        return "mid" if 0 <= prefix_len <= ((total_len - 32) // 16) * 16 else None
    if total_len == 32 or 48 <= total_len <= 128:
        return "small" if 0 <= prefix_len <= total_len - 16 else None
    return None


def solve_xxh3_64_at_block(
    buf: bytes | bytearray,
    target_hash: int,
    solve_block: int,
) -> bytes:
    """Solve 32 bytes at stripes (0, 1) of any full 1024-byte block `solve_block`.

    Walks backwards through every subsequent 1024-byte block's scramble so the
    32 solved bytes can sit inside an interior padding region (e.g., Wwise BKHD)
    while leaving the rest of the file untouched.
    """
    out = bytearray(buf)
    total_len = len(out)
    nb_blocks = (total_len - 1) // 1024
    last_start = nb_blocks * 1024
    if not 0 <= solve_block < nb_blocks:
        raise ValueError(f"solve_block {solve_block} out of range (nb_blocks={nb_blocks})")

    acc = _acc_init()
    _accumulate_blocks(acc, out, 0, solve_block)

    mv = memoryview(out)
    base = solve_block * 1024
    for s in range(16):
        _acc_512(
            acc,
            mv[base + s * 64: base + (s + 1) * 64],
            XXH3_K_SECRET[s * 8: s * 8 + 64],
            start_lane=2 if s in (0, 1) else 0,
        )
    pre_solve = acc[:]
    _scramble(acc, XXH3_K_SECRET[128:192])

    block_deltas: list[tuple[int, int]] = []
    for d in _iter_block_sums(out, solve_block + 1, nb_blocks):
        for i in range(8):
            acc[i] = (acc[i] + d[i]) & M64
        block_deltas.append((d[0], d[1]))
        _scramble(acc, XXH3_K_SECRET[128:192])

    tail_d = [0] * 8
    nb_stripes = ((total_len - 1) - last_start) // 64
    for s in range(nb_stripes):
        _acc_512(tail_d, mv[last_start + s * 64: last_start + (s + 1) * 64], XXH3_K_SECRET[s * 8: s * 8 + 64])
    _acc_512(tail_d, mv[total_len - 64: total_len], XXH3_K_SECRET[121:185])
    for i in range(8):
        acc[i] = (acc[i] + tail_d[i]) & M64

    target_mix0 = _target_mix(target_hash, total_len, acc)
    k0, k1 = struct.unpack_from("<QQ", XXH3_K_SECRET, 11)
    w0 = ((target_mix0 ^ k0) - tail_d[0]) & M64
    w1 = ((1 ^ k1) - tail_d[1]) & M64
    sk0, sk1 = struct.unpack_from("<QQ", XXH3_K_SECRET, 128)
    for d0, d1 in reversed(block_deltas):
        w0 = (_inv_scramble_lane(w0, sk0) - d0) & M64
        w1 = (_inv_scramble_lane(w1, sk1) - d1) & M64
    w0 = _inv_scramble_lane(w0, sk0)
    w1 = _inv_scramble_lane(w1, sk1)

    delta0 = (w0 - pre_solve[0]) & M64
    delta1 = (w1 - pre_solve[1]) & M64
    k0_a, k1_a = struct.unpack_from("<QQ", XXH3_K_SECRET, 0)
    k0_b, k1_b = struct.unpack_from("<QQ", XXH3_K_SECRET, 8)
    _write_window(out, base, base + 64, delta0, delta1, k0_a, k1_a, k0_b, k1_b)
    return bytes(out)


def solve_xxh3_64_suffix(
    prefix: bytes,
    total_len: int,
    target_hash: int,
    filler: bytes | None = None,
    *,
    zero_filler: bool = False,
) -> bytes:
    """Return a `total_len`-byte buffer starting with `prefix` whose xxh3_64 equals `target_hash`.

    `filler` gives the bytes after the prefix; without it they are random, or
    zeros when `zero_filler` is set (the solver then only writes its window).
    """
    mode = choose_construction(len(prefix), total_len)
    if mode is None:
        nb_blocks = (total_len - 1) // 1024
        last_start = nb_blocks * 1024
        tail = total_len - last_start
        raise ValueError(
            f"No closed-form window fits a {total_len}-byte chunk with a "
            f"{len(prefix)}-byte prefix (tail {tail} bytes, {nb_blocks} full blocks)."
        )

    buf = bytearray(total_len)
    if filler is not None:
        if len(prefix) + len(filler) != total_len:
            raise ValueError("len(prefix) + len(filler) must equal total_len")
        buf[:len(prefix)] = prefix
        buf[len(prefix):] = filler
    elif zero_filler:
        buf[:len(prefix)] = prefix
    else:
        buf[:len(prefix)] = prefix
        buf[len(prefix):] = os.urandom(total_len - len(prefix))

    acc = _acc_init()
    if mode == "small":
        _solve_small(buf, total_len, target_hash)
    elif mode == "mid":
        _solve_mid(buf, total_len, target_hash)
    elif mode == "tail":
        nb_blocks = (total_len - 1) // 1024
        last_start = nb_blocks * 1024
        plan = _tail_plan(total_len, last_start, len(prefix))
        assert plan is not None
        _solve_tail(acc, buf, total_len, target_hash, nb_blocks, last_start, plan)
    elif mode == "block":
        nb_blocks = (total_len - 1) // 1024
        last_start = nb_blocks * 1024
        _solve_block(acc, buf, total_len, target_hash, nb_blocks, last_start, len(prefix))
    else:  # last32
        nb_blocks = (total_len - 1) // 1024
        last_start = nb_blocks * 1024
        _solve_last32(acc, buf, total_len, target_hash, nb_blocks, last_start)
    return bytes(buf)


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify O(1) XXH3_64 suffix alignment on sample chunks.")
    parser.add_argument("orig_chunk", help="Original .zst chunk (provides target size and xxh3_64)")
    parser.add_argument("new_chunk", help="New .zst chunk (provides zstd frame prefix before skippable frame)")
    parser.add_argument("--zstd-end", type=int, default=6824, help="End offset of the zstd frame in new_chunk")
    parser.add_argument("--out", help="Optional output path for the aligned chunk")
    args = parser.parse_args()

    orig = open(args.orig_chunk, "rb").read()
    new = open(args.new_chunk, "rb").read()
    target_hash = xxhash.xxh3_64_intdigest(orig)
    total_len = len(orig)

    skip_payload_len = total_len - args.zstd_end - 8
    skip_hdr = struct.pack("<II", 0x184D2A50, skip_payload_len)
    prefix = new[: args.zstd_end] + skip_hdr

    aligned = solve_xxh3_64_suffix(prefix, total_len, target_hash)
    actual_hash = xxhash.xxh3_64_intdigest(aligned)
    print(f"target_len  : {total_len}")
    print(f"target_xxh3 : {target_hash:#018x}")
    print(f"actual_xxh3 : {actual_hash:#018x}")
    print(f"match       : {actual_hash == target_hash}")
    if args.out:
        open(args.out, "wb").write(aligned)
        print(f"wrote       : {args.out}")


if __name__ == "__main__":
    main()
