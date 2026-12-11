"""Placing skin packages in game WADs (injection.wadalign.build), on stand-in WADs.

The game's DATA/FINAL here is a temporary folder of small archives built by the
tests (a Global.wad.client lending GLOBAL_BORROW_SLOTS, a champion's WAD), and
the packages are small .fantome archives: nothing touches League. The port's
bytes are checked against WadAlign's own tool separately (see the WadAlign
integration notes); these tests cover what Rose adds around it.
"""
import random
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import zstandard

from injection.wadalign import build as build_module
from injection.wadalign.build import GLOBAL_BORROW_SLOTS, GameFilesPatched, PatchBuilder, build_patch
from injection.wadalign.propbin import PropBin
from injection.wadalign.wad import (
    content_digest, decompress, holds_patch, make_frame, path_hash, wad_toc_file, xx3, zstd_frame_end,
)
from injection.wadalign.xxh3_align import solve_xxh3_64_suffix


def make_wad(path: Path, files):
    """A WAD v3 archive at *path* holding *files* ({path hash: stored chunk});
    a chunk given as ("raw", bytes) is stored uncompressed (type 0)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    head = bytearray(272)
    head[:4] = b"RW\x03\x04"
    struct.pack_into("<I", head, 268, len(files))
    off = 272 + 32 * len(files)
    toc, data = bytearray(), bytearray()
    for ph, chunk in files.items():
        kind = 3
        if isinstance(chunk, tuple):
            kind, chunk = 0, chunk[1]
        usz = len(decompress(chunk)) if kind == 3 else len(chunk)
        toc += struct.pack("<QIIIBBHQ", ph, off, len(chunk), usz, kind, 0, 0, xx3(chunk))
        data += chunk
        off += len(chunk)
    path.write_bytes(bytes(head) + bytes(toc) + bytes(data))


def noise(n: int, seed: int) -> bytes:
    """Bytes zstd cannot shrink: a slot about as big compressed as not."""
    return random.Random(seed).randbytes(n)


def skin_bin(size: int = 300) -> bytes:
    pb = PropBin(3, [], [], [])
    pb.append_dummy(size, path_index=50)
    return pb.to_bytes()


def package(path: Path, champion: str, files):
    """A .fantome holding WAD/<champion>.wad.client with *files* ({game path: bytes})."""
    wad = path.with_suffix(".wad")
    make_wad(wad, {path_hash(p): make_frame(b, 3) for p, b in files.items()})
    with zipfile.ZipFile(path, "w") as z:
        z.write(wad, f"WAD/{champion}.wad.client")
        z.writestr("META/info.json", "{}")
    wad.unlink()
    return path


SKIN0 = "data/characters/annie/skins/skin0.bin"
TIBBERS = "data/characters/annietibbers/skins/skin0.bin"


class BuildCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.final = self.root / "FINAL"
        make_wad(self.final / "Global.wad.client",
                 {path_hash(p): make_frame(noise(8000, i), 3) for i, p in enumerate(GLOBAL_BORROW_SLOTS[:3])})
        make_wad(self.final / "Champions" / "Annie.wad.client", {
            path_hash(SKIN0): make_frame(noise(2000, 100), 3),
            path_hash(TIBBERS): make_frame(noise(50, 101), 3),  # too small even for a link stub
        })
        self.skin = package(self.root / "1001.fantome", "Annie", {SKIN0: skin_bin()})


class PlacementTests(BuildCase):
    def test_a_skin_goes_into_global_and_the_champion_links_to_it(self):
        p = build_patch([self.skin], self.final, 11)

        self.assertEqual([Path(w.game).name for w in p.wads], ["Global.wad.client", "Annie.wad.client"])
        self.assertEqual(p.final_dir, str(self.final))
        for w in p.wads:
            for s in w.slots:
                self.assertTrue(holds_patch(s.data))
        stub = PropBin.parse(decompress(p.wads[1].slots[0].data))
        self.assertEqual(len(stub.dependencies), 1)
        self.assertIn(stub.dependencies[0].decode(), GLOBAL_BORROW_SLOTS)

    def test_a_broken_package_leaves_only_itself_out(self):
        broken = self.root / "broken.fantome"
        with zipfile.ZipFile(broken, "w") as z:
            z.writestr("WAD/Annie.wad.client", b"RW" + b"\x00" * 300)
        builder = PatchBuilder(self.final, 11)
        with patch.object(build_module, "read_package", side_effect=[zstandard.ZstdError("bad frame"),
                                                                       build_module.read_package(self.skin)]):
            self.assertFalse(builder.add(broken))
            self.assertTrue(builder.add(self.skin))
        self.assertEqual(builder.skins, ["1001.fantome"])

    def test_a_second_skin_for_the_same_champion_is_left_out(self):
        builder = PatchBuilder(self.final, 11)
        self.assertTrue(builder.add(self.skin))
        used = (set(builder.used_pool), set(builder.used_slots))
        self.assertFalse(builder.add(package(self.root / "1002.fantome", "Annie", {SKIN0: skin_bin(400)})))
        self.assertEqual((builder.used_pool, builder.used_slots), used)
        self.assertEqual(builder.skins, ["1001.fantome"])

    def test_a_sub_character_that_fits_nowhere_is_left_out_alone(self):
        pkg = package(self.root / "1003.fantome", "Annie", {SKIN0: skin_bin(), TIBBERS: skin_bin(500)})
        builder = PatchBuilder(self.final, 11)
        self.assertTrue(builder.add(pkg))
        # Only skin0.bin took a Global slot: Tibbers' attempt was undone
        self.assertEqual(len(builder.used_pool), 1)
        slots = {s.off for w in builder.patch().wads for s in w.slots}
        tibbers_off = 272 + 32 * 2 + len(make_frame(noise(2000, 100), 3))
        self.assertNotIn(tibbers_off, slots)


class MapTwinTests(BuildCase):
    """A sub-character's BIN the game also ships in a map's WAD (Malzahar's
    Voidling, Zyra's seeds in Map11) goes in the map's copy too."""

    def setUp(self):
        super().setUp()
        game_tibbers = make_frame(noise(1000, 101), 3)
        make_wad(self.final / "Champions" / "Annie.wad.client", {
            path_hash(SKIN0): make_frame(noise(2000, 100), 3),
            path_hash(TIBBERS): game_tibbers,
        })
        for n in (11, 12):
            make_wad(self.final / "Maps" / "Shipping" / f"Map{n}.wad.client", {
                path_hash(f"data/maps/shipping/map{n}/map{n}.bin"): make_frame(noise(500, 200 + n), 3),
                path_hash(TIBBERS): game_tibbers,
            })
        make_wad(self.final / "Maps" / "Shipping" / "Map30.wad.client", {  # no copy
            path_hash("data/maps/shipping/map30/map30.bin"): make_frame(noise(500, 230), 3),
        })

    def tibbers(self, p):
        """{WAD name: what the patch writes at Tibbers' path in it}."""
        out = {}
        for w in p.wads:
            slot = wad_toc_file(w.game)[1].get(path_hash(TIBBERS))
            for s in w.slots:
                if slot and s.off == slot["off"]:
                    out[Path(w.game).name] = decompress(s.data)
        return out

    def place(self, tibbers_size: int, map_id):
        pkg = package(self.root / "1004.fantome", "Annie", {SKIN0: skin_bin(), TIBBERS: skin_bin(tibbers_size)})
        builder = PatchBuilder(self.final, map_id)
        self.assertTrue(builder.add(pkg))
        return builder, self.tibbers(builder.patch())

    def test_a_bin_that_fits_goes_in_the_map_s_copy_too(self):
        builder, written = self.place(500, 11)
        self.assertEqual(set(written), {"Annie.wad.client", "Map11.wad.client"})
        self.assertEqual(written["Annie.wad.client"], written["Map11.wad.client"])
        self.assertFalse(PropBin.parse(written["Map11.wad.client"]).dependencies)
        self.assertTrue(builder.map_dependent)

    def test_a_bin_hosted_in_global_is_linked_from_the_map_s_copy_too(self):
        builder, written = self.place(1200, 11)
        self.assertEqual(set(written), {"Annie.wad.client", "Map11.wad.client"})
        links = [PropBin.parse(b).dependencies for b in written.values()]
        self.assertEqual(links[0], links[1])
        self.assertEqual(len(links[0]), 1)
        self.assertIn(links[0][0].decode(), GLOBAL_BORROW_SLOTS)
        # One Global copy serves both: skin0.bin's part and Tibbers'
        self.assertEqual(len(builder.used_pool), 2)

    def test_an_unknown_map_writes_every_map_s_copy(self):
        builder, written = self.place(500, None)
        self.assertEqual(set(written), {"Annie.wad.client", "Map11.wad.client", "Map12.wad.client"})
        self.assertFalse(builder.map_dependent)

    def test_a_placement_kept_on_a_map_without_a_copy_is_not_used_on_one_with_it(self):
        plans_dir = self.root / "plans"
        pkg = package(self.root / "1004.fantome", "Annie", {SKIN0: skin_bin(), TIBBERS: skin_bin(500)})
        arena = PatchBuilder(self.final, 30, plan_dir=plans_dir)
        self.assertTrue(arena.add(pkg))
        self.assertEqual(set(self.tibbers(arena.patch())), {"Annie.wad.client"})
        self.assertTrue(arena.map_dependent)
        rift = PatchBuilder(self.final, 11, plan_dir=plans_dir)
        self.assertTrue(rift.add(pkg))
        self.assertEqual(set(self.tibbers(rift.patch())), {"Annie.wad.client", "Map11.wad.client"})


class CustomSkinFilesTests(BuildCase):
    """A custom skin with its own textures or effects goes to the general mod
    rules: the skin rules placed skin0.bin and left every texture out."""

    def placement(self, files):
        pkg = package(self.root / "custom.fantome", "Annie", files)
        builder = PatchBuilder(self.final, 11)
        with patch.object(PatchBuilder, "_place_mod", return_value=([], set(), set(), None)) as as_mod, \
                self.assertLogs("tracer", level="INFO") as logs:
            self.assertTrue(builder.add(pkg))
        return as_mod, "\n".join(logs.output)

    def test_a_skin_with_its_own_texture_is_placed_as_a_mod(self):
        texture = b"DDS |" + noise(3000, 7)
        as_mod, logs = self.placement({SKIN0: skin_bin(), "assets/custom/annie/glow.dds": texture})
        as_mod.assert_called_once()
        self.assertIn("1 of its files are not a skin's", logs)

    def test_rose_s_skins_with_interface_bins_and_voice_packs_keep_the_skin_rules(self):
        """Viego's, Jinx's, Mordekaiser's... (Rose 1.6.2 sent them to the mod rules)"""
        pkg = package(self.root / "234043.fantome", "Annie", {SKIN0: skin_bin()})
        with zipfile.ZipFile(pkg, "a") as z:
            for name, files in (("UI.wad.client", {"data/menu/skin_ui.bin": skin_bin(200)}),
                                ("Annie.en_US.wad.client", {"assets/sounds/vo.wpk": b"r3d2\x01\x00\x00\x00" + noise(500, 9)})):
                wad = self.root / name
                make_wad(wad, {path_hash(p): make_frame(b, 3) for p, b in files.items()})
                z.write(wad, f"WAD/{name}")
        builder = PatchBuilder(self.final, 11)
        with patch.object(PatchBuilder, "_place_mod") as as_mod:
            self.assertTrue(builder.add(pkg))
        as_mod.assert_not_called()

    def test_a_skin_with_its_own_mesh_is_placed_as_a_mod(self):
        as_mod, _logs = self.placement({SKIN0: skin_bin(), "assets/custom/annie/blade.scb": b"r3d2Mesh" + noise(400, 3)})
        as_mod.assert_called_once()

    def test_an_editor_s_text_files_change_nothing(self):
        """JSON and text BINs the game never reads: the skin rules still place it"""
        as_mod, _logs = self.placement({SKIN0: skin_bin(), "editor/design.json": b'{\n  "entries": []}',
                                        "editor/skin0.py": b"#PROP_text\ntype: string = \"PROP\""})
        as_mod.assert_not_called()


class SkinRulesKeyTests(BuildCase):
    """A change to the skin rules makes Rose's skin packages' placements
    again, and leaves the custom mods' (which a refresh would make again)."""

    def test_only_packages_named_by_a_skin_id_change_key(self):
        from injection.wadalign import plans

        custom = package(self.root / "custom.fantome", "Annie", {SKIN0: skin_bin()})
        before = plans.package_key(self.skin, 11), plans.package_key(custom, 11)
        with patch.object(plans, "SKIN_RULES", plans.SKIN_RULES + 1):
            after = plans.package_key(self.skin, 11), plans.package_key(custom, 11)
        self.assertNotEqual(before[0], after[0])
        self.assertEqual(before[1], after[1])

    def test_only_packages_with_interface_files_change_key_with_the_interface_rules(self):
        from injection.tests.test_wadalign_mods import mod_package
        from injection.wadalign import plans

        skin = package(self.root / "custom.fantome", "Annie", {SKIN0: skin_bin()})
        font = mod_package(self.root / "font.fantome", {"Bootstrap.windows.wad.client": {"ux/fonts": noise(300, 2)}})
        hud = mod_package(self.root / "hud.fantome", {"UI.wad.client": {"ux/hud/globals": noise(300, 3)}})
        before = [plans.package_key(p, 11) for p in (skin, font, hud)]
        with patch.object(plans, "UI_RULES", plans.UI_RULES + 1):
            after = [plans.package_key(p, 11) for p in (skin, font, hud)]
        self.assertEqual(before[:2], after[:2])
        self.assertNotEqual(before[2], after[2])


class CarrierSkinTests(BuildCase):
    """A custom skin put on a skin the player does not own: the custom skin
    goes first, so the files both change are the custom skin's."""

    def test_the_custom_skin_s_own_skin0_is_the_one_written(self):
        custom_bin = skin_bin(420)
        custom = package(self.root / "custom.fantome", "Annie", {
            SKIN0: custom_bin, "assets/custom/annie/glow.dds": b"DDS |" + noise(300, 8)})
        builder = PatchBuilder(self.final, 11)
        self.assertTrue(builder.add(custom))
        with self.assertLogs("tracer", level="INFO") as logs:
            self.assertFalse(builder.add(self.skin))  # the carrier: nothing of it left to write
        self.assertIn("the packages placed before it change all of its files", "\n".join(logs.output))
        self.assertEqual(builder.skins, ["custom.fantome"])

    def test_a_carrier_alone_is_placed_as_before(self):
        builder = PatchBuilder(self.final, 11)
        self.assertTrue(builder.add(self.skin))
        self.assertEqual(builder.skins, ["1001.fantome"])


class GameFilesTests(BuildCase):
    def test_game_files_that_still_hold_a_patch_are_refused(self):
        p = build_patch([self.skin], self.final, 11)
        # A patch written, and its record lost: the slots hold the patch, with the game's checksums
        for w in p.wads:
            with open(w.game, "r+b") as f:
                for s in w.slots:
                    f.seek(s.off)
                    f.write(s.data)
        with self.assertRaises(GameFilesPatched):
            build_patch([package(self.root / "1004.fantome", "Annie", {SKIN0: skin_bin(350)})], self.final, 11)

    def test_the_games_own_chunks_are_not_taken_for_a_patch(self):
        self.assertFalse(holds_patch(make_frame(noise(500, 7), 3)))
        self.assertFalse(holds_patch(b"not zstd"))


class FrameTests(unittest.TestCase):
    """A patched chunk is told from the game's by its shape, read from the
    frame's and its blocks' headers: nothing is decompressed."""

    SKIPPABLE = struct.pack("<II", 0x184D2A50, 4) + b"abcd" + bytes(32)

    def frames(self):
        text = (b"the quick brown fox jumps over the lazy dog " * 9000)[:300_000]
        yield "compressed", make_frame(text, 3)
        yield "several blocks", make_frame(noise(300_000, 1), 3)  # stored as it is, 128 KiB a block
        yield "a repeated byte", make_frame(bytes(400_000), 19)
        yield "small", make_frame(b"PROP", 3)
        yield "empty", make_frame(b"", 3)
        yield "with a checksum", zstandard.ZstdCompressor(level=3, write_checksum=True).compress(text)
        yield "no size written", zstandard.ZstdCompressor(level=3, write_content_size=False).compress(text)
        yield "sized for more", make_frame(text[:5000] + bytes(200_000), 19, size_hint=205_000)

    def test_a_frame_ends_where_the_decompressor_says(self):
        for name, frame in self.frames():
            with self.subTest(name):
                self.assertEqual(zstd_frame_end(frame), len(frame))
                reader = zstandard.ZstdDecompressor().decompressobj()
                reader.decompress(frame + self.SKIPPABLE)
                self.assertEqual(zstd_frame_end(frame + self.SKIPPABLE), len(frame))
                self.assertEqual(reader.unused_data, self.SKIPPABLE)

    def test_what_follows_the_frame_tells_a_patch(self):
        for name, frame in self.frames():
            with self.subTest(name):
                self.assertFalse(holds_patch(frame))
                self.assertTrue(holds_patch(frame + self.SKIPPABLE))
                self.assertFalse(holds_patch(frame + bytes(40)))  # not a skippable frame
                self.assertFalse(holds_patch(frame + self.SKIPPABLE[:7]))  # too short to be one
                self.assertFalse(holds_patch(frame + frame))  # a second frame

    def test_a_frame_that_is_cut_short_or_is_not_one_has_no_end(self):
        for name, frame in self.frames():
            with self.subTest(name):
                for cut in (0, 3, 5, 6, len(frame) // 2, len(frame) - 1):
                    self.assertIsNone(zstd_frame_end(frame[:cut]))
                    self.assertFalse(holds_patch(frame[:cut]))
        self.assertIsNone(zstd_frame_end(b"RW\x03\x04" + bytes(64)))
        self.assertIsNone(zstd_frame_end(self.SKIPPABLE))  # a skippable frame is not a zstd frame
        reserved = bytearray(make_frame(noise(500, 2), 3))
        reserved[4] |= 0x08
        self.assertIsNone(zstd_frame_end(bytes(reserved)))


class DigestTests(unittest.TestCase):
    def test_bytes_aligned_to_the_same_checksum_have_another_digest(self):
        """A slot's own bytes and a patch's have the same XXH3_64: the record
        tells them apart by content_digest."""
        own = noise(5000, 3)
        patched = solve_xxh3_64_suffix(noise(3000, 4), 5000, xx3(own), filler=bytes(2000))
        self.assertEqual(xx3(patched), xx3(own))
        self.assertNotEqual(content_digest(patched), content_digest(own))
        self.assertEqual(content_digest(own), content_digest(bytes(own)))


if __name__ == "__main__":
    unittest.main()


class SkinGameDataTests(BuildCase):
    """A skin package's GameData applies too: to its own files and to the game's BINs."""

    def test_a_skin_edits_its_own_bin_and_a_game_bin(self):
        import json

        from injection.wadalign.bintree import STRING, BinObject, Field, decode_object, encode_object, fnv1a, scalar

        champ_bin = "data/characters/annie/annie.bin"
        game_obj = BinObject(fnv1a("Characters/Annie"), fnv1a("CharacterRecord"),
                             [Field(fnv1a("name"), scalar(STRING, "Annie")),
                              Field(fnv1a("pad"), scalar(STRING, noise(1500, 7)))])
        game = PropBin(3, [], [game_obj.class_hash], [encode_object(game_obj)]).to_bytes()
        make_wad(self.final / "Champions" / "Annie.wad.client", {
            path_hash(SKIN0): make_frame(noise(2000, 100), 3),
            path_hash(champ_bin): make_frame(game, 3),
        })
        own_obj = BinObject(fnv1a("Characters/Annie/Skins/Skin0"), fnv1a("SkinCharacterDataProperties"),
                            [Field(fnv1a("skinName"), scalar(STRING, "old"))])
        own = PropBin(3, [], [own_obj.class_hash], [encode_object(own_obj)]).to_bytes()
        pkg = package(self.root / "1004.fantome", "Annie", {SKIN0: own})
        info = {"Layers": {"base": {"Priority": 0, "GameData": {"version": 1, "modules": [
            {"target": SKIN0, "edits": [{"Characters/Annie/Skins/Skin0": {"skinName": "new"}}]},
            {"target": champ_bin, "edits": [{"Characters/Annie": {"name": "Tib", "pad": "x"}}]},
        ]}}}}
        with zipfile.ZipFile(pkg, "a") as z:
            z.writestr("META/info.json", json.dumps(info))
        builder = PatchBuilder(self.final, 11)
        self.assertTrue(builder.add(pkg))
        p = builder.patch()

        found = {}
        for w in p.wads:
            for s in w.slots:
                pb = PropBin.parse(decompress(s.data))
                for i in range(pb.object_count):
                    obj = decode_object(pb.classes[i], pb.objects[i])
                    for f in obj.fields:
                        if f.name in (fnv1a("skinName"), fnv1a("name")):
                            found[f.name] = f.value.data
        self.assertEqual(found, {fnv1a("skinName"): b"new", fnv1a("name"): b"Tib"})

    def test_a_game_bin_edit_that_fits_nowhere_leaves_the_skin_in(self):
        import json

        from injection.wadalign.bintree import STRING, BinObject, Field, encode_object, fnv1a, scalar

        champ_bin = "data/characters/annie/annie.bin"
        game_obj = BinObject(fnv1a("Characters/Annie"), fnv1a("CharacterRecord"), [Field(fnv1a("name"), scalar(STRING, "A"))])
        make_wad(self.final / "Champions" / "Annie.wad.client", {
            path_hash(SKIN0): make_frame(noise(2000, 100), 3),
            path_hash(champ_bin): make_frame(PropBin(3, [], [game_obj.class_hash], [encode_object(game_obj)]).to_bytes(), 3),
        })
        info = {"Layers": {"base": {"GameData": {"version": 1, "modules": [
            {"target": champ_bin, "edits": [{"Characters/Annie": {"name": "A much longer name"}}]}]}}}}
        with zipfile.ZipFile(self.skin, "a") as z:
            z.writestr("META/info.json", json.dumps(info))
        builder = PatchBuilder(self.final, 11)
        self.assertTrue(builder.add(self.skin))
        self.assertEqual(builder.skins, ["1001.fantome"])
