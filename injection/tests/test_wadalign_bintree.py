"""Typed reading and writing of BIN objects (injection.wadalign.bintree)."""
import struct
import unittest

from injection.wadalign.bintree import (
    EMBED, F32, FILE, HASH, LINK, LIST, LIST2, MAP, OPTION, POINTER, STRING, U32, VEC3,
    BinObject, BinTreeError, Field, Struct, Value, clone, decode_object, encode_object, fnv1a, scalar,
)


def every_kind() -> BinObject:
    """An object holding a value of every kind, nested ones included."""
    inner = Struct(fnv1a("Inner"), [Field(fnv1a("n"), scalar(U32, 7)), Field(fnv1a("h"), scalar(HASH, 0xABCDEF12))])
    return BinObject(fnv1a("Objects/One"), fnv1a("Outer"), [
        Field(fnv1a("b"), scalar(1, True)),
        Field(fnv1a("i8"), scalar(2, -5)),
        Field(fnv1a("u64"), scalar(9, 1 << 40)),
        Field(fnv1a("f"), scalar(F32, 1.5)),
        Field(fnv1a("v3"), scalar(VEC3, (1.0, 2.0, 3.0))),
        Field(fnv1a("m44"), Value(14, bytes(range(64)))),
        Field(fnv1a("rgba"), scalar(15, (1, 2, 3, 4))),
        Field(fnv1a("s"), scalar(STRING, "assets/a.tex")),
        Field(fnv1a("h"), scalar(HASH, 0x12345678)),
        Field(fnv1a("file"), scalar(FILE, 0x1122334455667788)),
        Field(fnv1a("link"), scalar(LINK, fnv1a("Objects/Two"))),
        Field(fnv1a("flag"), scalar(135, True)),
        Field(fnv1a("list"), Value(LIST, (STRING, [scalar(STRING, "a"), scalar(STRING, "bc")]))),
        Field(fnv1a("list2"), Value(LIST2, (EMBED, [Value(EMBED, clone(inner))]))),
        Field(fnv1a("ptr"), Value(POINTER, clone(inner))),
        Field(fnv1a("null"), Value(POINTER, None)),
        Field(fnv1a("opt"), Value(OPTION, (U32, [scalar(U32, 3)]))),
        Field(fnv1a("none"), Value(OPTION, (U32, []))),
        Field(fnv1a("map"), Value(MAP, (HASH, POINTER, [(scalar(HASH, 5), Value(POINTER, clone(inner)))]))),
    ])


class RoundTripTests(unittest.TestCase):
    def test_every_kind_comes_back_byte_for_byte(self):
        blob = encode_object(every_kind())
        obj = decode_object(fnv1a("Outer"), blob)
        self.assertEqual(obj, every_kind())
        self.assertEqual(encode_object(obj), blob)

    def test_float_bits_are_kept(self):
        nan = struct.pack("<I", 0x7FC00001)  # a NaN with a payload
        obj = BinObject(1, 2, [Field(3, Value(F32, nan))])
        self.assertEqual(decode_object(2, encode_object(obj)).fields[0].value.data, nan)

    def test_a_truncated_object_is_refused(self):
        blob = encode_object(every_kind())
        with self.assertRaises(BinTreeError):
            decode_object(fnv1a("Outer"), blob[:-3])

    def test_clone_shares_nothing_that_can_change(self):
        a = every_kind()
        b = clone(a)
        b.fields[12].value.data[1].append(scalar(STRING, "x"))
        b.fields[14].value.data.fields[0].value = scalar(U32, 9)
        self.assertEqual(a, every_kind())


class HashWidthTests(unittest.TestCase):
    """Since patch 26.21 a hash may be stored in 8 bytes; the file does not say which."""

    def test_an_8_byte_hash_field_is_found_by_the_sizes(self):
        wide = Value(HASH, (0x1122334455667788).to_bytes(8, "little"))
        obj = BinObject(1, 2, [
            Field(fnv1a("name"), wide),
            Field(fnv1a("parts"), Value(LIST2, (EMBED, [Value(EMBED, Struct(7, [Field(8, scalar(U32, 1))]))]))),
        ])
        blob = encode_object(obj)
        back = decode_object(2, blob)
        self.assertEqual(back.fields[0].value.data, wide.data)
        self.assertEqual(encode_object(back), blob)

    def test_a_list_and_a_map_of_8_byte_hashes(self):
        wide = [Value(HASH, n.to_bytes(8, "little")) for n in (1 << 40, 2 << 40)]
        obj = BinObject(1, 2, [
            Field(3, Value(LIST, (HASH, wide))),
            Field(4, Value(MAP, (HASH, STRING, [(wide[0], scalar(STRING, "x"))]))),
            Field(5, scalar(HASH, 9)),  # a 4-byte one beside them
        ])
        blob = encode_object(obj)
        self.assertEqual(decode_object(2, blob), obj)


class ConcurrentRewriteTests(unittest.TestCase):
    def test_interleaved_rewrites_use_their_own_offsets(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier, local
        from unittest.mock import patch
        from injection.wadalign import bintree

        def blob(left, right):
            fields = [Field(i, Value(LIST, (STRING, [scalar(STRING, text)])))
                      for i, text in enumerate((left, right))]
            return encode_object(BinObject(1, 2, fields))

        source = blob("left", "right")
        replacements = {b"left": b"new-left", b"right": b"new-right"}
        barrier, state = Barrier(2), local()
        untouched = bintree._untouched

        def interleave(*args):
            if not getattr(state, "arrived", False):
                state.arrived = True
                barrier.wait(timeout=5)
            return untouched(*args)

        with patch.object(bintree, "_untouched", interleave), ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(bintree.rewrite_paths, source, replacements, {}, [source.index(key)])
                       for key in replacements]
            self.assertEqual([f.result() for f in futures], [blob("new-left", "right"), blob("left", "new-right")])



if __name__ == "__main__":
    unittest.main()
