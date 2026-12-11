#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A texture stored uncompressed, written the way the game stores its own.

The game keeps the textures of its interface (the HUD's atlases, the
scoreboard...) as TEX files of DXT5 blocks: one byte a pixel. A mod's are
often the same images saved uncompressed (BGRA8: four bytes a pixel), which
the overlay tools load as they are. Here a file goes in the slot the game has
for it, and that slot holds the game's size, not four times it; nothing Rose
can point elsewhere names an interface texture either. Written as DXT5, the
mod's texture is the size of the game's own and takes its slot.

DXT5 is lossy (16 pixels share two colours and two alphas, with steps
between): the encoder below takes, for each block of 4x4 pixels, the box of
its colours and the range of its alphas, which is exact for the flat and
simply shaded blocks an interface is mostly made of. It is the format the
game's own interface is in.
"""

from __future__ import annotations

import struct
from typing import Optional

import numpy as np

TEX_MAGIC = b"TEX\x00"
TEX_HEADER = 12  # magic, width, height (u16), then three bytes around the format, and the flags
TEX_DXT5 = 12
TEX_BGRA8 = 20


def tex_info(tex: bytes) -> Optional[tuple]:
    """(width, height, format, has mipmaps) of a TEX file's header; None when it is not one."""
    if len(tex) < TEX_HEADER or tex[:4] != TEX_MAGIC:
        return None
    width, height, _ext, fmt, _res, flags = struct.unpack_from("<HHBBBB", tex, 4)
    return width, height, fmt, bool(flags & 1)


def _to_565(c: np.ndarray) -> np.ndarray:
    r, g, b = (c[:, 0] * 31 + 127) // 255, (c[:, 1] * 63 + 127) // 255, (c[:, 2] * 31 + 127) // 255
    return (r << 11 | g << 5 | b).astype(np.uint32)


def _from_565(v: np.ndarray) -> np.ndarray:
    r, g, b = v >> 11 & 31, v >> 5 & 63, v & 31
    return np.stack([(r * 255 + 15) // 31, (g * 255 + 31) // 63, (b * 255 + 15) // 31], axis=1).astype(np.int32)


def encode_dxt5(bgra: np.ndarray) -> bytes:
    """The DXT5 (BC3) blocks of an image: (height, width, 4) bytes in B, G, R,
    A order, both sizes multiples of 4."""
    height, width, _ = bgra.shape
    px = bgra.reshape(height // 4, 4, width // 4, 4, 4).transpose(0, 2, 1, 3, 4).reshape(-1, 16, 4)
    rgb = px[:, :, 2::-1].astype(np.int32)
    alpha = px[:, :, 3].astype(np.int32)
    n = px.shape[0]

    # Alpha: the block's highest and lowest, and six steps between them
    a0, a1 = alpha.max(axis=1), alpha.min(axis=1)
    span = np.maximum(a0 - a1, 1)[:, None]
    level = ((a0[:, None] - alpha) * 14 + span) // (2 * span)  # 0 is a0, 7 is a1
    a_index = np.where(level == 0, 0, np.where(level == 7, 1, level + 1)).astype(np.uint64)
    a_index[a0 == a1] = 0
    a_bits = np.zeros(n, dtype=np.uint64)
    for i in range(16):
        a_bits |= a_index[:, i] << np.uint64(3 * i)

    # Colour: the box of the pixels that show (what a clear pixel holds is not
    # seen), its two corners as the ends, two steps between
    shown = alpha > 0
    high = np.where(shown[:, :, None], rgb, -1).max(axis=1)
    low = np.where(shown[:, :, None], rgb, 256).min(axis=1)
    nothing = ~shown.any(axis=1)
    high[nothing] = 0
    low[nothing] = 0
    c0, c1 = _to_565(high), _to_565(low)
    swap = c0 < c1
    c0, c1 = np.where(swap, c1, c0), np.where(swap, c0, c1)
    e0, e1 = _from_565(c0), _from_565(c1)
    axis = e0 - e1
    length = np.maximum((axis * axis).sum(axis=1), 1)[:, None]
    along = ((rgb - e1[:, None, :]) * axis[:, None, :]).sum(axis=2)  # 0 at e1, length at e0
    step = np.clip((along * 6 + length) // (2 * length), 0, 3)  # 0 is e1, 3 is e0
    c_index = np.choose(step, [1, 3, 2, 0]).astype(np.uint32)
    c_index[c0 == c1] = 0
    c_bits = np.zeros(n, dtype=np.uint32)
    for i in range(16):
        c_bits |= c_index[:, i] << np.uint32(2 * i)

    out = np.zeros((n, 16), dtype=np.uint8)
    out[:, 0], out[:, 1] = a0, a1
    for k in range(6):
        out[:, 2 + k] = (a_bits >> np.uint64(8 * k)) & np.uint64(255)
    out[:, 8], out[:, 9] = c0 & 255, c0 >> 8
    out[:, 10], out[:, 11] = c1 & 255, c1 >> 8
    for k in range(4):
        out[:, 12 + k] = (c_bits >> np.uint32(8 * k)) & np.uint32(255)
    return out.tobytes()


def decode_dxt5(blocks: bytes, width: int, height: int) -> np.ndarray:
    """The image DXT5 blocks hold, (height, width, 4) bytes in B, G, R, A
    order: what the game shows of them (the tests compare it with the source)."""
    b = np.frombuffer(blocks, dtype=np.uint8).reshape(-1, 16).astype(np.int64)
    n = b.shape[0]
    a0, a1 = b[:, 0], b[:, 1]
    a_bits = sum(b[:, 2 + k] << (8 * k) for k in range(6))
    a_palette = np.zeros((n, 8), dtype=np.int64)
    a_palette[:, 0], a_palette[:, 1] = a0, a1
    for i in range(1, 7):
        few = ((5 - i) * a0 + i * a1) // 5 if i < 5 else np.full(n, 0 if i == 5 else 255)
        a_palette[:, i + 1] = np.where(a0 > a1, ((7 - i) * a0 + i * a1) // 7, few)
    rows = np.arange(n)
    alpha = np.stack([a_palette[rows, (a_bits >> (3 * i)) & 7] for i in range(16)], axis=1)
    e0, e1 = _from_565(b[:, 8] | b[:, 9] << 8), _from_565(b[:, 10] | b[:, 11] << 8)
    c_palette = np.stack([e0, e1, (2 * e0 + e1) // 3, (e0 + 2 * e1) // 3], axis=1)
    c_bits = sum(b[:, 12 + k] << (8 * k) for k in range(4))
    colour = np.stack([c_palette[rows, (c_bits >> (2 * i)) & 3] for i in range(16)], axis=1)
    px = np.concatenate([colour[:, :, ::-1], alpha[:, :, None]], axis=2)
    return px.reshape(height // 4, width // 4, 4, 4, 4).transpose(0, 2, 1, 3, 4).reshape(height, width, 4).astype(np.uint8)


def _mip_dims(width: int, height: int, mipmaps: bool) -> list[tuple[int, int]]:
    dims = [(width, height)]
    while mipmaps and (width, height) != (1, 1):
        width, height = max(1, width // 2), max(1, height // 2)
        dims.append((width, height))
    return dims


def bgra_tex_as_dxt5(tex: bytes, header: Optional[bytes] = None) -> Optional[bytes]:
    """Encode a BGRA8 TEX in BC3, preserving its smallest-first mip order."""
    info = tex_info(tex)
    if info is None:
        return None
    width, height, fmt, mipmaps = info
    if fmt != TEX_BGRA8 or width % 4 or height % 4 or not width or not height:
        return None
    if header is None:
        header = tex[:9] + bytes([TEX_DXT5]) + tex[10:TEX_HEADER]
    elif tex_info(header) != (width, height, TEX_DXT5, mipmaps):
        return None  # The supplied header must describe the payload we encode.
    if not mipmaps:
        if len(tex) != TEX_HEADER + width * height * 4:
            return None
        bgra = np.frombuffer(tex, dtype=np.uint8, offset=TEX_HEADER).reshape(height, width, 4)
        return bytes(header[:TEX_HEADER]) + encode_dxt5(bgra)

    dims = _mip_dims(width, height, True)
    if len(tex) != TEX_HEADER + sum(w * h * 4 for w, h in dims):
        return None
    pos = TEX_HEADER
    parts = [bytes(header[:TEX_HEADER])]
    for w, h in reversed(dims):
        size = w * h * 4
        mip = np.frombuffer(tex, dtype=np.uint8, count=size, offset=pos).reshape(h, w, 4)
        pos += size
        if w % 4 or h % 4:
            mip = np.pad(mip, ((0, -h % 4), (0, -w % 4), (0, 0)), mode="edge")
        parts.append(encode_dxt5(mip))
    return b"".join(parts)
