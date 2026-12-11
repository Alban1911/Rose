"""A mod's GameData: declared edits of the game's BINs (injection.wadalign.gamedata)."""
import json
import struct
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import xxhash

from injection.wadalign.bintree import (
    EMBED, F32, FILE, HASH, LINK, LIST, MAP, POINTER, STRING, U32, VEC3,
    BinObject, Field, Struct, Value, decode_object, encode_object, encode_value, fnv1a, scalar,
)
from injection.wadalign.gamedata import apply_edits, make_override_reader, parse_path, parse_ptch, read_declarations
from injection.wadalign.objindex import GameIndex, WadIndex
from injection.wadalign.propbin import PropBin

SKIN = "Maps/Shipping/Map11/MapSkins/Winter"
SHOP = "Maps/Chunks/Shop"


def item(n: int) -> Value:
    return Value(POINTER, Struct(fnv1a("Item"), [Field(fnv1a("n"), scalar(U32, n))]))


def game_bin() -> bytes:
    skin = BinObject(fnv1a(SKIN), fnv1a("MapSkin"), [
        Field(fnv1a("mMapContainerLink"), scalar(STRING, "Maps/Winter")),
        Field(fnv1a("mGrassTintTexture"), scalar(FILE, 1)),
        Field(fnv1a("container"), scalar(LINK, fnv1a("Maps/Winter"))),
        Field(fnv1a("scale"), scalar(F32, 1.0)),
        Field(fnv1a("tint"), scalar(VEC3, (0.0, 0.0, 0.0))),
        Field(fnv1a("resolvers"), Value(LIST, (STRING, [scalar(STRING, "a"), scalar(STRING, "b")]))),
        Field(fnv1a("settings"), Value(EMBED, Struct(fnv1a("Settings"), [
            Field(fnv1a("count"), scalar(U32, 1)), Field(fnv1a("name"), scalar(STRING, "x"))]))),
    ])
    shop = BinObject(fnv1a(SHOP), fnv1a("Chunk"), [
        Field(fnv1a("items"), Value(MAP, (HASH, POINTER, [(scalar(HASH, 1), item(1)), (scalar(HASH, 2), item(2))]))),
    ])
    objs = [skin, shop]
    return PropBin(3, [b"DATA/Linked.bin"], [o.class_hash for o in objs], [encode_object(o) for o in objs]).to_bytes()


def winter_shop() -> BinObject:
    return BinObject(fnv1a("Maps/Chunks/WinterShop"), fnv1a("Chunk"), [
        Field(fnv1a("items"), Value(MAP, (HASH, POINTER, [(scalar(HASH, 7), item(70)), (scalar(HASH, 8), item(80))]))),
    ])


def objects(data: bytes):
    pb = PropBin.parse(data)
    return {pb.object_path(i): decode_object(pb.classes[i], pb.objects[i]) for i in range(pb.object_count)}, pb


def value(obj: BinObject, name: str) -> Value:
    return next(f.value for f in obj.fields if f.name == fnv1a(name))


def edit(body, read_entry=lambda h: None):
    return apply_edits(game_bin(), [("test", body)], read_entry)


class SetTests(unittest.TestCase):
    def test_each_kind_takes_the_type_the_bin_holds(self):
        out, report = edit({SKIN: {
            "mMapContainerLink": "Maps/Normal",
            "mGrassTintTexture": "assets/grass.tex",
            "container": "Maps/Normal",
            "scale": 2,
            "tint": [1, 0.5, 0.25],
        }})
        self.assertEqual(report.skipped, [])
        skin = objects(out)[0][fnv1a(SKIN)]
        self.assertEqual(value(skin, "mMapContainerLink").data, b"Maps/Normal")
        self.assertEqual(value(skin, "mGrassTintTexture").as_int(), xxhash.xxh64_intdigest(b"assets/grass.tex"))
        self.assertEqual(value(skin, "container").as_int(), fnv1a("Maps/Normal"))
        self.assertEqual(struct.unpack("<f", value(skin, "scale").data)[0], 2.0)
        self.assertEqual(struct.unpack("<3f", value(skin, "tint").data), (1.0, 0.5, 0.25))

    def test_a_block_descends_into_a_struct_and_a_dotted_path_does_the_same(self):
        for body in ({"settings": {"count": 5}}, {"settings.count": 5}):
            out, report = edit({SKIN: body})
            self.assertEqual(report.skipped, [])
            settings = value(objects(out)[0][fnv1a(SKIN)], "settings").data
            self.assertEqual(settings.get(fnv1a("count")).value.as_int(), 5)
            self.assertEqual(settings.get(fnv1a("name")).value.data, b"x")

    def test_a_wrong_type_is_skipped_and_the_rest_applies(self):
        out, report = edit({SKIN: {"scale": "big", "container": "Maps/Normal"}})
        self.assertEqual(len(report.skipped), 1)
        self.assertIn("KindMismatch", report.skipped[0])
        self.assertEqual(value(objects(out)[0][fnv1a(SKIN)], "container").as_int(), fnv1a("Maps/Normal"))

    def test_an_object_the_bin_lacks_is_skipped(self):
        out, report = edit({"Maps/Nothing": {"scale": 1}})
        self.assertIn("MissingObject", report.skipped[0])
        self.assertEqual(out, game_bin())

    def test_untouched_objects_keep_their_bytes(self):
        out, _ = edit({SKIN: {"scale": 3}})
        before, after = PropBin.parse(game_bin()), PropBin.parse(out)
        self.assertEqual(before.objects[1], after.objects[1])


class ContainerTests(unittest.TestCase):
    def test_lists_add_and_remove(self):
        out, report = edit({SKIN: {"+resolvers": ["c"], "-resolvers": ["a"]}})
        self.assertEqual(report.skipped, [])
        items = value(objects(out)[0][fnv1a(SKIN)], "resolvers").data[1]
        self.assertEqual([v.data for v in items], [b"b", b"c"])

    def test_maps_add_by_key_from_references_and_remove(self):
        def read_entry(h):
            return winter_shop() if h == fnv1a("Maps/Chunks/WinterShop") else None
        out, report = edit({SHOP: {
            "+items": {"0x00000007": {"ref": "Maps/Chunks/WinterShop:items{7}"},
                       "0x00000002": {"ref": "Maps/Chunks/WinterShop:items{8}"}},
            "-items": ["0x00000001"],
        }}, read_entry)
        self.assertEqual(report.skipped, [])
        pairs = value(objects(out)[0][fnv1a(SHOP)], "items").data[2]
        got = {k.as_int(): v.data.get(fnv1a("n")).value.as_int() for k, v in pairs}
        self.assertEqual(got, {2: 80, 7: 70})

    def test_a_map_item_is_reached_by_its_key(self):
        out, report = edit({SHOP: {"items{2}": {"pointer": {"class": "Item", "set": {"n": 9}}}}})
        self.assertEqual(report.skipped, [])
        pairs = dict((k.as_int(), v) for k, v in value(objects(out)[0][fnv1a(SHOP)], "items").data[2])
        self.assertEqual(pairs[2].data.get(fnv1a("n")).value.as_int(), 9)

    def test_a_reference_to_an_entry_the_game_lacks_is_skipped(self):
        _out, report = edit({SHOP: {"+items": {"0x00000009": {"ref": "Maps/None:items{1}"}}}})
        self.assertIn("ReferenceMissingEntry", report.skipped[0])


class ObjectTests(unittest.TestCase):
    """objects: objects created (a clone, or of a class) with their set, and removed"""

    COPY = "Maps/Chunks/ShopCopy"

    def test_a_clone_copies_its_source_then_its_set_applies(self):
        out, report = edit({"objects": {self.COPY: {"clone": SHOP, "set": {
            "items": {"ref": "Maps/Chunks/WinterShop:items"}}}}},
            read_entry=lambda h: winter_shop() if h == fnv1a("Maps/Chunks/WinterShop") else None)
        self.assertEqual(report.skipped, [])
        self.assertEqual(report.objects, 1)
        objs, pb = objects(out)
        copy = objs[fnv1a(self.COPY)]
        self.assertEqual(copy.class_hash, fnv1a("Chunk"))
        self.assertEqual(value(copy, "items"), value(winter_shop(), "items"))
        self.assertEqual(value(objs[fnv1a(SHOP)], "items").data[2][0][1], item(1))  # the source is unchanged
        self.assertEqual(pb.object_count, 3)

    def test_the_entry_edits_of_the_same_edit_apply_to_a_created_object(self):
        out, report = edit({"objects": {self.COPY: {"clone": SKIN}}, self.COPY: {"scale": 2.0}})
        self.assertEqual(report.skipped, [])
        objs, _ = objects(out)
        self.assertEqual(value(objs[fnv1a(self.COPY)], "scale").data, struct.pack("<f", 2.0))
        self.assertEqual(value(objs[fnv1a(SKIN)], "scale").data, struct.pack("<f", 1.0))

    def test_an_object_of_a_class_the_bin_holds_is_built_empty(self):
        out, report = edit({"objects": {"Maps/New": {"class": "Chunk"}, "Maps/Odd": {"class": "NoSuchClass"}}})
        objs, _ = objects(out)
        self.assertEqual((objs[fnv1a("Maps/New")].class_hash, objs[fnv1a("Maps/New")].fields), (fnv1a("Chunk"), []))
        self.assertNotIn(fnv1a("Maps/Odd"), objs)
        self.assertEqual(len(report.skipped), 1)
        self.assertIn("UnknownClass", report.skipped[0])

    def test_an_object_is_removed_after_the_entry_edits(self):
        out, report = edit({"objects": {SHOP: {"remove": True}, "Maps/Gone": {"remove": True}}})
        objs, pb = objects(out)
        self.assertNotIn(fnv1a(SHOP), objs)
        self.assertEqual(pb.object_count, 1)
        self.assertEqual(report.objects, 1)
        self.assertIn("RemovalUnmatched", report.skipped[0])

    def test_what_cannot_be_created_is_reported_and_the_rest_applies(self):
        out, report = edit({"objects": {
            SKIN: {"clone": SHOP},  # exists
            "Maps/A": {"clone": "Maps/Nothing"},  # no such source
            "Maps/B": {"clone": "Maps/A"},  # created in the same edit: not a source yet
            "Maps/C": {"clone": SHOP, "class": "Chunk"},  # two shapes at once
            "Maps/D": {"clone": SHOP},
        }})
        reasons = " ".join(report.skipped)
        for reason in ("ObjectExists", "SourceMissing", "ObjectBodyShape"):
            self.assertIn(reason, reasons)
        self.assertEqual(len(report.skipped), 4)
        objs, _ = objects(out)
        self.assertIn(fnv1a("Maps/D"), objs)
        self.assertEqual(value(objs[fnv1a(SKIN)], "scale").data, struct.pack("<f", 1.0))

    def test_a_clone_names_itself_where_its_source_named_itself(self):
        from injection.wadalign.gamedata import _rewrite_own_path

        source, name = "Maps/Things/Source", "Maps/Things/Copy"
        def obj():
            return BinObject(fnv1a(source), fnv1a("Thing"), [
                Field(fnv1a("self"), Value(HASH, fnv1a(source).to_bytes(4, "little"))),
                Field(fnv1a("path64"), Value(HASH, xxhash.xxh3_64_intdigest(source.lower().encode()).to_bytes(8, "little"))),
                Field(fnv1a("path"), scalar(STRING, source.upper())),
                Field(fnv1a("other"), scalar(STRING, "Maps/Things/Other")),
            ])
        copy = obj()
        _rewrite_own_path(copy, source, fnv1a(source), name, fnv1a(name))
        self.assertEqual(value(copy, "self").data, fnv1a(name).to_bytes(4, "little"))
        self.assertEqual(value(copy, "path64").data, xxhash.xxh3_64_intdigest(name.lower().encode()).to_bytes(8, "little"))
        self.assertEqual(value(copy, "path").data, name.encode())
        self.assertEqual(value(copy, "other").data, b"Maps/Things/Other")
        # A name spelled as a hash: only the object hash is known to name it
        hashed = obj()
        _rewrite_own_path(hashed, source, fnv1a(source), "0x12345678", 0x12345678)
        self.assertEqual(value(hashed, "self").data, (0x12345678).to_bytes(4, "little"))
        self.assertEqual(value(hashed, "path").data, source.upper().encode())


def ptch(deleted=(), entries=(), records=()):
    data = bytearray(b"PTCH" + struct.pack("<II", 1, len(deleted)))
    for name in deleted:
        data.extend(struct.pack("<I", fnv1a(name)))
    data.extend(PropBin(3, [], [obj.class_hash for obj in entries],
                        [encode_object(obj) for obj in entries]).to_bytes())
    data.extend(struct.pack("<I", len(records)))
    for name, path, val in records:
        path_bytes = path.encode()
        payload = struct.pack("<BH", val.kind, len(path_bytes)) + path_bytes + encode_value(val)
        data.extend(struct.pack("<II", fnv1a(name), len(payload)) + payload)
    return bytes(data)


class OverrideTests(unittest.TestCase):
    def test_deleted_objects_take_precedence_and_other_objects_are_added_or_replaced(self):
        original, _ = objects(game_bin())
        replacement = BinObject(fnv1a(SHOP), fnv1a("Replacement"), [])
        new = winter_shop()
        entries = [original[fnv1a(SKIN)], replacement, new]
        blob = ptch(deleted=[SKIN], entries=entries)
        parsed = parse_ptch(blob)
        self.assertEqual(parsed.deleted, [fnv1a(SKIN)])
        self.assertEqual(parsed.objects, [(obj.class_hash, encode_object(obj)) for obj in entries])
        out, report = apply_edits(game_bin(), [("base", {"overrides": ["patch.ptch"]})],
                                  lambda h: None, lambda layer, path: blob)
        self.assertEqual(report.skipped, [])
        self.assertEqual(report.objects, 3)
        self.assertEqual(objects(out)[0], {replacement.path_hash: replacement, new.path_hash: new})

    def test_records_update_fields_and_containers_and_skip_only_unresolved_paths(self):
        wide_hash = Value(HASH, bytes.fromhex("1122334455667788"))
        records = [
            ("Maps/Unknown", "scale", scalar(F32, 99)),
            (SKIN, "settings.count", scalar(U32, 42)),
            (SKIN, "nonexistent.child", scalar(U32, 0)),
            (SKIN, "resolvers[1]", scalar(STRING, "updated")),
            (SKIN, "resolvers[2]", scalar(STRING, "out of range")),
            (SHOP, "items{2}.n", scalar(U32, 22)),
            (SKIN, "newHash", wide_hash),
        ]
        blob = ptch(records=records)
        self.assertEqual([(r.object_hash, r.path, r.value) for r in parse_ptch(blob).patches],
                         [(fnv1a(name), path, val) for name, path, val in records])
        out, report = apply_edits(game_bin(), [("test", {"overrides": ["patch.ptch"]})],
                                  lambda h: None, lambda layer, path: blob)
        self.assertEqual(report.records, 4)
        self.assertEqual(len(report.skipped), 3)
        for diagnostic, reason in zip(report.skipped, ("MissingObject", "MissingProperty", "IndexOutOfRange")):
            self.assertIn("OverrideRecordSkipped: " + reason, diagnostic)
        objs, _ = objects(out)
        skin = objs[fnv1a(SKIN)]
        self.assertEqual(value(skin, "settings").data.get(fnv1a("count")).value.as_int(), 42)
        self.assertEqual([v.data for v in value(skin, "resolvers").data[1]], [b"a", b"updated"])
        self.assertEqual(value(skin, "newHash"), wide_hash)
        self.assertEqual([v for _, v in value(objs[fnv1a(SHOP)], "items").data[2]], [item(1), item(22)])

    def test_unreadable_files_and_invalid_headers_or_paths(self):
        valid = ptch()
        cases = [
            ("missing.ptch", None, "OverrideUnreadable"),
            ("magic.ptch", b"JUNK" + valid[4:], "OverrideInvalid"),
            ("version.ptch", valid[:4] + struct.pack("<I", 2) + valid[8:], "OverrideInvalid"),
            ("deps.ptch", valid[:20] + struct.pack("<I", 1) + valid[24:], "OverrideInvalid"),
            ("../escape.ptch", valid, "OverrideInvalid"),
            ("foo.rito", valid, "OverrideInvalid"),
        ]
        for path, blob, reason in cases:
            with self.subTest(path=path):
                reads = []
                def read(layer, rel):
                    reads.append(rel)
                    return blob
                out, report = apply_edits(game_bin(), [("module", {"overrides": [path]})], lambda h: None, read)
                self.assertEqual(reads, [] if path in ("../escape.ptch", "foo.rito") else [path])
                self.assertEqual(out, game_bin())
                self.assertEqual(len(report.skipped), 1)
                self.assertIn(reason, report.skipped[0])

    @patch("injection.wadalign.gamedata._MAX_OVERRIDE_BYTES", 64)
    def test_oversized_fantome_override_is_unreadable(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "oversized.fantome"
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("META/game_data/base/patch.ptch", b"x" * 65)
            read = make_override_reader(path)
            with self.assertRaisesRegex(ValueError, "override file exceeds size limit"):
                read("base", "patch.ptch")
            data = game_bin()
            out, report = apply_edits(data, [("module", {"overrides": ["patch.ptch"]}, "base")],
                                      lambda h: None, read)
            self.assertEqual(out, data)
            self.assertEqual(len(report.skipped), 1)
            self.assertIn("OverrideUnreadable", report.skipped[0])

    def test_case_variant_override_entries_are_ambiguous(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "ambiguous.fantome"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("META/game_data/base/Patch.ptch", b"a")
                archive.writestr("META/game_data/base/patch.ptch", b"b")
            with self.assertRaisesRegex(ValueError, "ambiguous duplicate override entry"):
                make_override_reader(path)("base", "patch.ptch")

    def test_fantome_override_is_applied_before_clones_and_entry_edits(self):
        copy = "Maps/WinterCopy"
        body = {SKIN: {"scale": 3}, "objects": {copy: {"clone": SKIN}}, "overrides": ["patch.ptch"]}
        declarations = {"version": 1, "modules": [{"target": "data/test.bin", "edits": [body]}]}
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "override.fantome"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("META/info.json", json.dumps({"Layers": {"base": {"GameData": declarations}}}))
                archive.writestr("META/game_data/base/patch.ptch", ptch(records=[(SKIN, "scale", scalar(F32, 2))]))
            module, = read_declarations(path)
            out, report = apply_edits(game_bin(), [(module.label, module.edits[0], module.layer)],
                                      lambda h: None, make_override_reader(path))
        self.assertEqual(report.skipped, [])
        self.assertEqual((report.records, report.objects, report.properties), (1, 1, 1))
        objs, _ = objects(out)
        self.assertEqual(value(objs[fnv1a(copy)], "scale"), scalar(F32, 2))
        self.assertEqual(value(objs[fnv1a(SKIN)], "scale"), scalar(F32, 3))


class IndexTests(unittest.TestCase):
    def test_warm_builds_two_wads_in_parallel_and_round_trips_the_disk_format(self):
        from injection.tests.test_wadalign_build import make_wad
        from injection.wadalign.wad import make_frame

        with tempfile.TemporaryDirectory() as root:
            final, cache = Path(root) / "FINAL", Path(root) / "cache"
            index = GameIndex(final, cache)
            paths = [final / "A.wad.client", final / "B.wad.client"]
            frame = make_frame(game_bin())
            for i, path in enumerate(paths):
                make_wad(path, {20 + i: frame, 10 + i: frame})
            barrier = threading.Barrier(2)
            build = WadIndex.build
            def synchronized_build(*args):
                barrier.wait(timeout=10)
                return build(*args)
            with patch("injection.wadalign.objindex.os.cpu_count", return_value=4), \
                    patch.object(WadIndex, "build", side_effect=synchronized_build):
                self.assertTrue(index.warm())
            for i, path in enumerate(paths):
                expected = b"RWOI1" + struct.pack("<IIQQ", 2, 4, 10 + i, 20 + i)
                for name in (SKIN, SHOP):
                    expected += struct.pack("<IIII", fnv1a(name), 1, fnv1a(name), 0)
                cached, = cache.glob(f"{path.name}.*.idx")
                self.assertEqual(cached.read_bytes(), expected)
                built = index.of(str(path))
                restored = WadIndex.from_bytes(str(path), built.toc_id, expected)
                self.assertEqual(restored.objects, {fnv1a(name): [20 + i, 10 + i] for name in (SKIN, SHOP)})
                self.assertEqual(restored.to_bytes(), expected)
                self.assertEqual(built.to_bytes(), expected)


class LinkTests(unittest.TestCase):
    def test_links_are_added_and_removed(self):
        out, report = edit({"links": ["DATA/New.bin"], "-links": ["data/linked.bin"]})
        self.assertEqual(report.skipped, [])
        self.assertEqual(objects(out)[1].dependencies, [b"DATA/New.bin"])


class PathTests(unittest.TestCase):
    def test_paths(self):
        self.assertEqual(parse_path("a.b[2].c{key.x}"),
                         [(fnv1a("a"), []), (fnv1a("b"), [("index", 2)]), (fnv1a("c"), [("key", "key.x")])])
        self.assertEqual(parse_path("0x0000abcd"), [(0xABCD, [])])


class DeclarationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_every_layer_in_order_from_info_json_and_yaml(self):
        info = {"Layers": {
            "snow": {"Priority": 3, "GameData": {"version": 1, "modules": [
                {"name": "No snow", "target": "data/x.bin", "edits": [{SKIN: {"scale": 1}}]}]}},
            "base": {"Priority": 0, "GameData": {"version": 1, "modules": [
                {"target": "data/x.bin", "edits": [{SKIN: {"scale": 2}}]}]}},
            "lights": {"Priority": 2},
        }}
        yaml_text = "version: 1\nmodules:\n  - target: data/y.bin\n    edits:\n      - " + SKIN + ":\n" \
                    "          scale: !f32 3\n          container: !ref Maps/Other:container\n"
        path = self.root / "mod.fantome"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("META/info.json", json.dumps(info))
            z.writestr("META/game_data/lights/game_data.yaml", yaml_text)
        modules = read_declarations(path)
        self.assertEqual([(m.layer, m.target) for m in modules],
                         [("base", "data/x.bin"), ("lights", "data/y.bin"), ("snow", "data/x.bin")])
        self.assertEqual(modules[1].edits[0][SKIN], {"scale": {"f32": 3}, "container": {"ref": "Maps/Other:container"}})


if __name__ == "__main__":
    unittest.main()
