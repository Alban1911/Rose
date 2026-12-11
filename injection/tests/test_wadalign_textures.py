"""A mod's uncompressed texture written as the game stores its own (injection.wadalign.textures)."""
import struct
import unittest

import numpy as np

from injection.wadalign.textures import (
    TEX_BGRA8, TEX_DXT5, TEX_HEADER, bgra_tex_as_dxt5, decode_dxt5, encode_dxt5, tex_info,
)


def tex(width, height, fmt, pixels: bytes, flags=0) -> bytes:
    return b"TEX\x00" + struct.pack("<HHBBBB", width, height, 1, fmt, 0, flags) + pixels


def image(width, height, paint) -> np.ndarray:
    """(height, width, 4) B, G, R, A bytes from paint(x, y) -> (b, g, r, a)."""
    out = np.zeros((height, width, 4), dtype=np.uint8)
    for y in range(height):
        for x in range(width):
            out[y, x] = paint(x, y)
    return out


class Dxt5Tests(unittest.TestCase):
    def roundtrip(self, bgra):
        height, width, _ = bgra.shape
        blocks = encode_dxt5(bgra)
        self.assertEqual(len(blocks), width * height)  # a byte a pixel
        return decode_dxt5(blocks, width, height)

    def test_flat_blocks_come_back_as_they_were(self):
        """What an interface is mostly made of: flat colour, and clear"""
        bgra = image(16, 8, lambda x, y: (255, 255, 255, 255) if x < 8 else (0, 0, 0, 0))
        np.testing.assert_array_equal(self.roundtrip(bgra), bgra)

    def test_a_flat_colour_is_within_the_formats_precision(self):
        bgra = image(8, 8, lambda x, y: (37, 141, 203, 255))
        back = self.roundtrip(bgra).astype(int)
        self.assertLessEqual(np.abs(back - bgra.astype(int)).max(), 4)  # 5, 6 and 5 bits a channel

    def test_a_shaded_block_stays_close(self):
        bgra = image(16, 16, lambda x, y: (10 + 12 * x, 40 + 9 * y, 200 - 6 * x, 255))
        back = self.roundtrip(bgra).astype(int)
        self.assertLess(np.abs(back - bgra.astype(int)).mean(), 6)

    def test_alpha_keeps_its_steps(self):
        bgra = image(4, 4, lambda x, y: (200, 200, 200, [0, 85, 170, 255][x]))
        back = self.roundtrip(bgra).astype(int)
        self.assertLessEqual(np.abs(back[:, :, 3] - bgra[:, :, 3].astype(int)).max(), 20)

    def test_what_a_clear_pixel_holds_does_not_tint_its_block(self):
        """A clear pixel is often black; its neighbours must not darken"""
        bgra = image(4, 4, lambda x, y: (0, 0, 0, 0) if x == 0 else (240, 240, 240, 255))
        back = self.roundtrip(bgra).astype(int)
        self.assertGreaterEqual(back[:, 1:, :3].min(), 236)
        self.assertEqual(int(back[:, 0, 3].max()), 0)


class TexTests(unittest.TestCase):
    def setUp(self):
        self.pixels = image(8, 8, lambda x, y: (30 * x, 20 * y, 128, 255)).tobytes()
        self.game_header = tex(8, 8, TEX_DXT5, b"")[:TEX_HEADER]

    def test_an_uncompressed_texture_becomes_the_size_of_the_games(self):
        mine = tex(8, 8, TEX_BGRA8, self.pixels)
        out = bgra_tex_as_dxt5(mine, self.game_header)
        self.assertEqual(len(out), TEX_HEADER + 8 * 8)  # a quarter of its pixels' bytes
        self.assertEqual(out[:TEX_HEADER], self.game_header)
        self.assertEqual(tex_info(out), (8, 8, TEX_DXT5, False))

    def test_its_own_header_serves_when_the_games_is_not_given(self):
        out = bgra_tex_as_dxt5(tex(8, 8, TEX_BGRA8, self.pixels))
        self.assertEqual(tex_info(out), (8, 8, TEX_DXT5, False))

    def test_incompatible_output_headers_are_rejected(self):
        source = tex(8, 8, TEX_BGRA8, self.pixels)
        for header in (self.game_header[:-1], b"NOPE" + self.game_header[4:],
                       tex(4, 8, TEX_DXT5, b""), tex(8, 4, TEX_DXT5, b""),
                       tex(8, 8, TEX_BGRA8, b""), tex(8, 8, TEX_DXT5, b"", flags=1)):
            with self.subTest(header=header):
                self.assertIsNone(bgra_tex_as_dxt5(source, header))

    def test_what_is_not_a_plain_uncompressed_texture_is_left_alone(self):
        self.assertIsNone(bgra_tex_as_dxt5(tex(8, 8, TEX_DXT5, bytes(64))))  # compressed already
        self.assertIsNone(bgra_tex_as_dxt5(tex(8, 8, TEX_BGRA8, self.pixels, flags=1)))  # with mipmaps
        self.assertIsNone(bgra_tex_as_dxt5(tex(8, 8, TEX_BGRA8, self.pixels[:-4])))  # cut short
        self.assertIsNone(bgra_tex_as_dxt5(tex(6, 6, TEX_BGRA8, bytes(6 * 6 * 4))))  # not whole blocks
        self.assertIsNone(bgra_tex_as_dxt5(b"DDS " + bytes(200)))
        self.assertIsNone(tex_info(b"TEX"))


class MipTextureTests(unittest.TestCase):
    def test_supplied_header_must_describe_the_whole_mip_chain(self):
        source = tex(8, 8, TEX_BGRA8, bytes(4 * (1 + 4 + 16 + 64)), flags=1)
        self.assertIsNone(bgra_tex_as_dxt5(source, tex(8, 8, TEX_DXT5, b"")))
        header = tex(8, 8, TEX_DXT5, b"", flags=5)  # Extra non-mip flags are preserved.
        self.assertEqual(bgra_tex_as_dxt5(source, header)[:TEX_HEADER], header)

    def test_complete_chains_store_smallest_mip_first(self):
        for size in (8, 16):
            with self.subTest(size=size):
                levels = [1 << i for i in range(size.bit_length())]
                mips = [image(n, n, lambda x, y, n=n: (255 if n == 1 else 0, 255 if n == 2 else 0,
                                                        0 if n < 4 else 8 * x, 255)) for n in levels]
                source = tex(size, size, TEX_BGRA8, b"".join(mip.tobytes() for mip in mips), flags=5)
                out = bgra_tex_as_dxt5(source)
                self.assertEqual(out[:TEX_HEADER], tex(size, size, TEX_DXT5, b"", flags=5))
                self.assertEqual(len(out), TEX_HEADER + sum(16 * ((n + 3) // 4) ** 2 for n in levels))
                pos = TEX_HEADER
                for n, mip in zip(levels, mips):
                    padded = max(4, n)
                    end = pos + padded * padded
                    result = decode_dxt5(out[pos:end], padded, padded)[:n, :n]
                    if n < 4:
                        np.testing.assert_array_equal(result, mip)
                    else:
                        self.assertLessEqual(np.abs(result.astype(int) - mip.astype(int)).max(), 5)
                    pos = end



if __name__ == "__main__":
    unittest.main()
