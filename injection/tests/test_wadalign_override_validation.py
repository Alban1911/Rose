"""Parser and ZIP-reader validation only; fixtures never touch game files."""
import struct
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest.mock import patch

from injection.wadalign import gamedata
from injection.wadalign.bintree import NONE, OPTION, U32, encode_value, scalar


def document(objects=(), records=()):
    # PROP v3: no deletions or dependencies. The outer envelope is built
    # independently of the parser from ordinary small property values.
    out = bytearray(b"PTCH" + struct.pack("<II", 1, 0) + b"PROP")
    out += struct.pack("<III", 3, 0, len(objects))
    for kind, _ in objects:
        out += struct.pack("<I", kind)
    for _, blob in objects:
        out += struct.pack("<I", len(blob)) + blob
    out += struct.pack("<I", len(records))
    for value in records:
        body = struct.pack("<BH", value.kind, 1) + b"a" + encode_value(value)
        out += struct.pack("<II", 1, len(body)) + body
    return bytes(out)


class OverrideValidationTests(unittest.TestCase):
    def test_exact_duplicate_rejected_even_after_a_clean_read(self):
        name = "META/game_data/base/note.ptch"
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "notes.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr(name, b"one")
            read = gamedata.make_override_reader(path)
            self.assertEqual(read("base", "note.ptch"), b"one")
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)  # zipfile reports the duplicate too
                with zipfile.ZipFile(path, "a") as archive:
                    archive.writestr(name, b"two")
                    archive.writestr("META/game_data/base/other.ptch", b"three")
            with self.assertRaisesRegex(ValueError, "ambiguous duplicate"):
                read("base", "note.ptch")
            self.assertEqual(read("base", "other.ptch"), b"three")
            self.assertIsNone(read("base", "missing.ptch"))

    def test_minimum_field_headers_fit_without_decoding_opaque_values(self):
        # A payload-less field is legal; its name and kind still occupy 5 bytes.
        blob = struct.pack("<IHIB", 1, 1, 2, NONE)
        with patch.object(gamedata, "decode_object", side_effect=AssertionError):
            self.assertEqual(gamedata.parse_ptch(document([(23, blob)])).objects, [(23, blob)])
        with self.assertRaisesRegex(ValueError, "field headers"):
            gamedata.parse_ptch(document([(23, blob[:-1])]))

    def test_adjacent_values_are_decoded_from_separate_record_slices(self):
        values = [scalar(U32, 17), scalar(U32, 18)]
        with patch.object(gamedata, "_read_value", wraps=gamedata._read_value) as decode:
            parsed = gamedata.parse_ptch(document(records=values))
        self.assertEqual([r.value for r in parsed.patches], values)
        self.assertEqual([(bytes(c.args[0]), c.args[1]) for c in decode.call_args_list],
                         [(encode_value(v), 0) for v in values])

    def test_option_records_hold_at_most_one_value(self):
        # Build the record directly: encode_value already rejects two items.
        def option_record(count):
            body = struct.pack("<BHcBB", OPTION, 1, b"a", U32, count) + struct.pack("<I", 7) * count
            return document()[:-4] + struct.pack("<III", 1, 1, len(body)) + body

        for count in (0, 1):
            value = gamedata.parse_ptch(option_record(count)).patches[0].value
            self.assertEqual(value.data, (U32, [scalar(U32, 7)] * count))
        with self.assertRaisesRegex(ValueError, "at most one"):
            gamedata.parse_ptch(option_record(2))

    def test_direct_reader_enforces_byte_limit(self):
        raw = document()
        with patch.object(gamedata, "_MAX_OVERRIDE_BYTES", len(raw)):
            self.assertEqual(gamedata.parse_ptch(raw).patches, [])
        with patch.object(gamedata, "_MAX_OVERRIDE_BYTES", len(raw) - 1):
            with self.assertRaisesRegex(ValueError, "size limit"):
                gamedata.parse_ptch(raw)

if __name__ == "__main__":
    unittest.main()
