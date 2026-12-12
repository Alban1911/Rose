"""Ordinary archive-reader safeguards, using tiny inputs and disposable files only."""

import io
import struct
import tempfile
import unittest
import zipfile
from collections import OrderedDict
from pathlib import Path
from unittest.mock import patch

import zstandard

from injection.wadalign import wad


class ArchiveLimitTests(unittest.TestCase):
    def test_package_reader_rejects_an_ordinary_member_past_eof(self):
        from injection.wadalign.mods import read_mod_files

        head = bytearray(wad.HEADER_SIZE)
        head[:4] = b"RW\x03\x04"
        struct.pack_into("<I", head, 268, 1)
        row = struct.pack("<QIIIBBHQ", 1, len(head) + wad.ENTRY_SIZE, 4, 4, 0, 0, 0, wad.xx3(b"abcd"))
        with tempfile.TemporaryDirectory() as root:
            package = Path(root) / "short.fantome"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("WAD/sample.wad.client", head + row + b"abc")
            with self.assertRaisesRegex(ValueError, "WAD entry outside archive"):
                read_mod_files(package)

    def test_shared_ranges_and_empty_member_at_eof_are_valid(self):
        head = bytearray(wad.HEADER_SIZE)
        head[:4] = b"RW\x03\x04"
        struct.pack_into("<I", head, 268, 3)
        start = len(head) + 3 * wad.ENTRY_SIZE
        rows = b"".join(struct.pack("<QIIIBBHQ", key, start, 3, 3, 0, 0, 0, wad.xx3(b"abc"))
                        for key in (1, 2))
        rows += struct.pack("<QIIIBBHQ", 3, start + 3, 0, 0, 0, 0, 0, wad.xx3(b""))
        toc = wad.wad_toc_data(head + rows + b"abc")
        self.assertEqual([(e["off"], e["csz"]) for e in toc.values()], [(start, 3), (start, 3), (start + 3, 0)])

    @patch.object(wad, "_MAX_SUBCHUNK_TOC_BYTES", 16)
    def test_sibling_exact_size_then_over_limit(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(wad._sibling_tables, clear=True):
            archive = Path(root) / "sample.wad.client"
            sibling = archive.with_suffix(".SubChunkTOC")
            sibling.write_bytes(bytes(16))
            self.assertEqual(wad.load_subchunk_toc(archive), bytes(16))
            sibling.write_bytes(bytes(17))
            with self.assertRaisesRegex(ValueError, "exceeds size limit"):
                wad.load_subchunk_toc(archive)

    @patch.object(wad, "_MAX_SUBCHUNK_TOC_BYTES", 8)
    def test_cache_evicts_least_recently_used_by_byte_total(self):
        cache = OrderedDict()
        wad._store_table(cache, "first", b"1234")
        wad._store_table(cache, "second", b"5678")
        wad._store_table(cache, "missing", None)
        self.assertEqual(wad._cached_table(cache, "first"), b"1234")
        wad._store_table(cache, "third", b"abcd")
        self.assertNotIn("second", cache)
        self.assertEqual(list(cache), ["missing", "first", "third"])

    def test_embedded_table_extent_cannot_extend_past_archive(self):
        name = "sample.wad.client"
        key = wad.path_hash("sample.wad.SubChunkTOC")
        for kind in (0, 3):
            toc = {key: {"off": 1, "csz": 4, "type": kind}}
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, "outside archive"):
                wad.find_subchunk_toc_in_wad(name, b"abcd", toc)

    def test_compressed_table_reader_stops_at_end_of_member(self):
        table = bytes(32)
        frame = zstandard.ZstdCompressor().compress(table)
        stream = io.BytesIO(frame + b"following entry")
        source = wad._TableSlice(stream, len(frame))
        self.assertEqual(wad._decompress_bounded(source, len(table)), table)
        self.assertEqual(stream.read(), b"following entry")

    def test_present_metadata_range_is_not_treated_as_an_absent_table(self):
        data = b"abc"
        row = struct.pack("<IIQ", len(data), len(data), wad.xx3(data))
        for decode in (wad.decompress_subchunks, wad.decompress_subchunks_prefix):
            with self.subTest(decode=decode.__name__), self.assertRaisesRegex(ValueError, "SubChunkTOC range"):
                decode(data, 1, 1, row)

    def test_aggregate_rows_checked_against_parent_before_decode(self):
        data = b"ab"
        table = b"".join(struct.pack("<IIQ", 1, 1, wad.xx3(part)) for part in (b"a", b"b"))
        with patch.object(wad, "_entry_subchunks", return_value=(0, 2, table)):
            self.assertEqual(wad.read_wad_entry("unused", {"type": 4, "usz": 2}, data), data)
            for wrong_size in (1, 3):
                with self.subTest(wrong_size=wrong_size), patch.object(wad, "_subchunks") as decode:
                    with self.assertRaisesRegex(ValueError, "do not match WAD entry"):
                        wad.read_wad_entry("unused", {"type": 4, "usz": wrong_size}, data)
                    decode.assert_not_called()

    def test_multiframe_without_table_honors_parent_length(self):
        encoder = zstandard.ZstdCompressor()
        frames = encoder.compress(b"abc") + encoder.compress(b"de")
        with patch.object(wad, "_entry_subchunks", return_value=(0, 0, None)):
            self.assertEqual(wad.read_wad_entry("unused", {"type": 4, "usz": 5}, frames), b"abcde")
            for wrong_size in (4, 6):
                with self.subTest(wrong_size=wrong_size), self.assertRaises(ValueError):
                    wad.read_wad_entry("unused", {"type": 4, "usz": wrong_size}, frames)

    def test_negative_prefix_does_not_mean_read_everything(self):
        with self.assertRaisesRegex(ValueError, "negative prefix"):
            wad.decompress_subchunks_prefix(b"", 0, 0, None, -1)
