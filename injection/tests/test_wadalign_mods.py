"""Placing custom mods (a font, a map...) in game WADs (injection.wadalign.mods),
on stand-in WADs: nothing touches League."""
import json
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from injection.tests.test_wadalign_build import make_wad, noise
from injection.wadalign import mods as mods_module
from injection.wadalign.build import PatchBuilder
from injection.wadalign.mods import (
    _host_order, _is_sound_pack, hash_offsets, pad_payload, prop_strings, raw_slot_takes, tex_as_dds,
    wanted_hashes,
)
from injection.wadalign.propbin import PropBin
from injection.wadalign.wad import decompress, holds_patch, make_frame, path_hash, xx3

DUMMY_CLASS = 0x45CD899F  # the class of the objects a BIN is padded with
FONT_SMALL = "ASSETS/UX/Fonts/Small.ttf"
FONT_BIG = "ASSETS/UX/Fonts/Big.ttf"
FONT_CONFIG = "data/menu/fontconfig.bin"
HOSTS = ["assets/ux/tft/host_a.tex", "assets/ux/tft/host_b.tex", "assets/ux/tft/host_c.tex"]
MAP_BIN = "data/characters/turret/skins/skin0.bin"


def prop(paths=(), size=200):
    """A BIN naming *paths* (as dependencies) with an object of *size* bytes."""
    pb = PropBin(3, [p.encode("latin1") for p in paths], [], [])
    pb.append_dummy(size, path_index=50)
    return pb.to_bytes()


def noisy_prop(paths=(), size=3000, seed=0):
    """A BIN naming *paths* that zstd cannot shrink much (as real ones): its slot is big enough to align in."""
    pb = PropBin(3, [p.encode("latin1") for p in paths], [], [])
    text = bytes(65 + b % 26 for b in noise(size, seed))
    pb.objects.append(struct.pack("<IH", 0x7F000001, 1) + struct.pack("<IBH", 0x11112222, 0x10, len(text)) + text)
    pb.classes.append(0x12345678)
    return pb.to_bytes()


def ttf(n: int, seed: int) -> bytes:
    return b"\x00\x01\x00\x00" + noise(n - 4, seed)


def mod_package(path: Path, wads):
    """A .fantome with WAD/<name> holding {game path: bytes} per WAD name."""
    with zipfile.ZipFile(path, "w") as z:
        for name, files in wads.items():
            wad = path.with_suffix("." + name)
            make_wad(wad, {path_hash(p): make_frame(b, 3) for p, b in files.items()})
            z.write(wad, f"WAD/{name}")
            wad.unlink()
        z.writestr("META/info.json", "{}")
    return path


class ModCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.final = self.root / "FINAL"
        make_wad(self.final / "Global.wad.client",
                 {path_hash(p): make_frame(noise(20000, i), 3) for i, p in enumerate(HOSTS)})
        self.font = ttf(6000, 1)
        make_wad(self.final / "Bootstrap.windows.wad.client", {
            path_hash(FONT_SMALL): make_frame(noise(3000, 2), 3),  # smaller than the mod's font
            path_hash(FONT_BIG): make_frame(noise(9000, 3), 3),  # holds it
            path_hash(FONT_CONFIG): make_frame(noisy_prop([FONT_SMALL, FONT_BIG], seed=11), 3),
        })
        make_wad(self.final / "Maps" / "Shipping" / "Map11.wad.client", {
            path_hash(MAP_BIN): make_frame(noise(1500, 9), 3),  # a real BIN slot: big enough to align in
        })
        make_wad(self.final / "Maps" / "Shipping" / "Map11.fr_FR.wad.client", {
            path_hash("assets/sounds/vo/announcer_events.bnk"): make_frame(noise(4000, 4), 3),
        })
        hosts = self.root / "host_slots.json"
        hosts.write_text(json.dumps({"slots": HOSTS}))
        p = patch.object(mods_module, "HOST_SLOTS_FILE", hosts)
        p.start()
        self.addCleanup(p.stop)

    def bin_strings(self, patch_, wad_name, game_path):
        """The paths a placed BIN names, through the stub to its hosted parts if it was moved."""
        data = self.slot_bytes(patch_, wad_name, game_path)
        names = set(prop_strings(data).values())
        hosted = [n for n in names if n in HOSTS]
        for host in hosted:
            names |= set(prop_strings(self.slot_bytes(patch_, "Global.wad.client", host)).values())
        return names - set(hosted)

    def slot_bytes(self, patch_, wad_name, game_path):
        from injection.wadalign.wad import wad_toc_file
        wad = next(w for w in patch_.wads if Path(w.game).name == wad_name)
        _, toc = wad_toc_file(wad.game)
        off = toc[path_hash(game_path)]["off"]
        return next(decompress(s.data) for s in wad.slots if s.off == off)


class FontTests(ModCase):
    def test_one_font_for_many_paths_is_written_once_and_the_config_points_at_it(self):
        mod = mod_package(self.root / "font.fantome",
                          {"Bootstrap.windows.wad.client": {FONT_SMALL: self.font, FONT_BIG: self.font}})
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.add(mod))
        p = b.patch()

        wad = next(w for w in p.wads if Path(w.game).name == "Bootstrap.windows.wad.client")
        self.assertEqual(len(wad.slots), 2)  # the font once, and the config (or its link)
        self.assertEqual(self.slot_bytes(p, "Bootstrap.windows.wad.client", FONT_BIG)[:len(self.font)], self.font)
        self.assertEqual(self.bin_strings(p, "Bootstrap.windows.wad.client", FONT_CONFIG), {FONT_BIG})
        for w in p.wads:
            for s in w.slots:
                self.assertTrue(holds_patch(s.data))

    def boot_offsets(self, p):
        from injection.wadalign.wad import wad_toc_file
        wad = next(w for w in p.wads if Path(w.game).name == "Bootstrap.windows.wad.client")
        _, toc = wad_toc_file(wad.game)
        at = {e["off"]: ph for ph, e in toc.items()}
        return {at[s.off] for s in wad.slots}

    def test_a_font_the_game_has_at_another_path_is_pointed_at_and_not_written(self):
        """A mod that puts one of the game's own fonts in place of others: no
        bytes of it are written, the config names the game's copy, and no
        other package writes that copy's slot"""
        from injection.wadalign.build import _wkey

        game_big = noise(9000, 3)  # the game's own Big.ttf
        mod = mod_package(self.root / "font.fantome", {"Bootstrap.windows.wad.client": {FONT_SMALL: game_big}})
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.add(mod))
        self.assertIn((_wkey(str(self.final / "Bootstrap.windows.wad.client")), path_hash(FONT_BIG)), b.used_slots)
        other = mod_package(self.root / "other.fantome", {"Bootstrap.windows.wad.client": {FONT_BIG: ttf(6000, 9)}})
        b.add(other)  # it may not write the copy the first one points at
        p = b.patch()
        self.assertNotIn(path_hash(FONT_SMALL), self.boot_offsets(p))
        self.assertNotIn(path_hash(FONT_BIG), self.boot_offsets(p))
        self.assertEqual(self.bin_strings(p, "Bootstrap.windows.wad.client", FONT_CONFIG), {FONT_BIG})

    def test_a_slot_packages_may_borrow_is_the_last_home_for_a_replaced_file(self):
        """It may be the only one big enough for another file with no slot of its own"""
        from injection.wadalign.build import _wkey

        font = ttf(2500, 5)  # both slots hold it; the small one is the one others may borrow
        mod = mod_package(self.root / "font.fantome",
                          {"Bootstrap.windows.wad.client": {FONT_SMALL: font, FONT_BIG: font}})
        b = PatchBuilder(self.final, 11)
        lendable = {(_wkey(str(self.final / "Bootstrap.windows.wad.client")), path_hash(FONT_SMALL))}
        with patch.object(mods_module.ModPlacer, "_lendable", return_value=lendable):
            self.assertTrue(b.add(mod))
        p = b.patch()
        self.assertEqual(self.slot_bytes(p, "Bootstrap.windows.wad.client", FONT_BIG)[:len(font)], font)
        self.assertEqual(self.bin_strings(p, "Bootstrap.windows.wad.client", FONT_CONFIG), {FONT_BIG})

    def test_a_file_nothing_names_and_that_does_not_fit_is_left_out(self):
        lonely = "ASSETS/UX/Fonts/Lonely.ttf"
        make_wad(self.final / "Bootstrap.windows.wad.client", {
            path_hash(lonely): make_frame(noise(3000, 5), 3),
            path_hash(FONT_CONFIG): make_frame(noisy_prop([FONT_BIG], seed=12), 3),
        })
        mod = mod_package(self.root / "font.fantome", {"Bootstrap.windows.wad.client": {lonely: self.font}})
        b = PatchBuilder(self.final, 11)
        self.assertFalse(b.add(mod))
        self.assertEqual(b.skins, [])


class BinTests(ModCase):
    def test_a_bin_that_fits_stays_in_its_slot(self):
        mod = mod_package(self.root / "map.fantome", {"Map11.wad.client": {MAP_BIN: prop(size=40)}})
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.add(mod))
        self.assertEqual([Path(w.game).name for w in b.patch().wads], ["Map11.wad.client"])

    def test_a_bin_too_big_is_hosted_in_global_and_linked_from_its_slot(self):
        big = noisy_prop(size=5000, seed=20)
        mod = mod_package(self.root / "map.fantome", {"Map11.wad.client": {MAP_BIN: big}})
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.add(mod))
        p = b.patch()

        self.assertEqual([Path(w.game).name for w in p.wads], ["Global.wad.client", "Map11.wad.client"])
        stub = PropBin.parse(self.slot_bytes(p, "Map11.wad.client", MAP_BIN))
        host = stub.dependencies[0].decode()
        self.assertIn(host, HOSTS)
        hosted = PropBin.parse(self.slot_bytes(p, "Global.wad.client", host))
        real = [o for o, c in zip(hosted.objects, hosted.classes) if c != DUMMY_CLASS]
        self.assertEqual(real, PropBin.parse(big).objects)

    def test_an_interface_bin_too_big_is_left_out_not_put_in_borrowed_slots(self):
        """The game crashed opening its loading screen on a cursor's BIN linking
        its parts in borrowed slots"""
        cursor = "ux/hud/globals"
        make_wad(self.final / "UI.wad.client", {path_hash(cursor): make_frame(noise(1500, 12), 3),
                                               path_hash(ATLAS): make_frame(noise(4000, 13), 3)})
        mod = mod_package(self.root / "cursor.fantome", {"UI.wad.client": {
            cursor: noisy_prop(size=5000, seed=21), ATLAS: b"DDS " + noise(3000, 14)}})
        b = PatchBuilder(self.final, 11)
        with self.assertLogs("tracer", level="WARNING") as logs:
            self.assertTrue(b.add(mod))
        p = b.patch()

        self.assertEqual([Path(w.game).name for w in p.wads], ["UI.wad.client"])
        self.assertEqual(b.used_pool, set())
        self.assertEqual(len(p.wads[0].slots), 1)  # the texture, not the BIN
        self.assertTrue(any("left out BIN" in line and "interface BIN" in line for line in logs.output))

    def test_only_the_interface_s_bins_never_link_borrowed_files(self):
        from injection.wadalign.mods import links_borrowed_files

        final = Path("C:/Riot Games/League of Legends/Game/DATA/FINAL")
        for wad in ("Champions/Viego.wad.client", "Maps/Shipping/Map11.wad.client", "Bootstrap.windows.wad.client",
                    "Global.wad.client"):
            self.assertTrue(links_borrowed_files(str(final / wad)), wad)
        for wad in ("UI.wad.client", "UI.fr_FR.wad.client"):
            self.assertFalse(links_borrowed_files(str(final / wad)), wad)

    def test_two_mods_never_take_the_same_borrowed_slot(self):
        # Two WADs the same game loads (another map's would not be placed)
        make_wad(self.final / "Maps" / "Shipping" / "Common.wad.client", {path_hash(MAP_BIN): make_frame(noise(1500, 10), 3)})
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.add(mod_package(self.root / "a.fantome", {"Map11.wad.client": {MAP_BIN: prop(size=5000)}})))
        hosts_taken = set(b.used_pool)
        self.assertTrue(b.add(mod_package(self.root / "b.fantome", {"Common.wad.client": {MAP_BIN: prop(size=5000)}})))
        self.assertTrue(hosts_taken < b.used_pool)


class GameWadTests(ModCase):
    def test_a_language_the_client_does_not_have_goes_to_its_own(self):
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.game_wad("Map11.ja_JP.wad.client").endswith("Map11.fr_FR.wad.client"))
        self.assertTrue(b.game_wad("map11.wad.client").endswith("Map11.wad.client"))
        self.assertIsNone(b.game_wad("Map99.wad.client"))
        self.assertTrue(b.base_wad(b.game_wad("Map11.ja_JP.wad.client")).endswith("Map11.wad.client"))

    def test_uncompressed_slots_are_left_out(self):
        wpk = "assets/sounds/vo/announcer_audio.wpk"
        make_wad(self.final / "Maps" / "Shipping" / "Map11.fr_FR.wad.client", {path_hash(wpk): make_frame(noise(100, 6), 3)})
        # The stand-in writer stores everything as zstd: mark this slot uncompressed
        path = self.final / "Maps" / "Shipping" / "Map11.fr_FR.wad.client"
        data = bytearray(path.read_bytes())
        data[272 + 20] = 0
        path.write_bytes(bytes(data))
        b = PatchBuilder(self.final, 11)
        self.assertFalse(b.add(mod_package(self.root / "vo.fantome", {"Map11.ja_JP.wad.client": {wpk: noise(50, 7)}})))


class OtherMapTests(ModCase):
    """A mod made for several maps (an announcer): only this game's map is loaded."""

    def setUp(self):
        super().setUp()
        make_wad(self.final / "Maps" / "Shipping" / "Map12.wad.client",
                 {path_hash("assets/aram/banner.dds"): make_frame(noise(4000, 90), 3)})
        self.rift = {"Map11.wad.client": {MAP_BIN: prop(size=300)}}
        self.aram = {"Map12.wad.client": {"assets/aram/banner.dds": b"DDS " + noise(3000, 91)}}

    def wads(self, mod, map_id):
        b = PatchBuilder(self.final, map_id)
        self.assertTrue(b.add(mod))
        return sorted(Path(w.game).name for w in b.patch().wads)

    def test_only_the_files_for_this_game_s_map_are_placed(self):
        mod = mod_package(self.root / "both.fantome", {**self.rift, **self.aram})
        self.assertEqual(self.wads(mod, 11), ["Map11.wad.client"])
        self.assertEqual(self.wads(mod, 12), ["Map12.wad.client"])

    def test_a_mod_for_another_map_only_is_placed_with_nothing_to_write(self):
        # Not a mod the game rejects: there is just nothing of it on this map
        self.assertEqual(self.wads(mod_package(self.root / "aram.fantome", self.aram), 11), [])


class FileValueTests(unittest.TestCase):
    """The file values of a BIN (a path's hash after its type byte) that are
    among the hashes looked for."""

    def bin_with(self, *hashes):
        raw = b"PROP" + bytes(12)
        for h in hashes:
            raw += b"\x12" + struct.pack("<Q", h) + bytes(3)
        # A list of two files: 0x80, item type 0x12, size, count, the items
        return raw + b"\x80\x12" + struct.pack("<II", 20, 2) + struct.pack("<QQ", 0xAAAA, 0xBBBB) + bytes(8)

    def test_the_hashes_looked_for_are_found_where_they_are(self):
        raw = self.bin_with(5, 0xFFFFFFFFFFFFFFFF, 77)
        found = hash_offsets(raw, {5, 77, 0xBBBB, 123456})
        self.assertEqual(sorted(h for _at, h in found), [5, 77, 0xBBBB])
        for at, h in found:
            self.assertEqual(struct.unpack_from("<Q", raw, at)[0], h)

    def test_a_value_above_every_hash_looked_for_is_not_one(self):
        self.assertEqual(hash_offsets(self.bin_with(0xFFFFFFFFFFFFFFFF), {5, 77}), [])

    def test_hashes_sorted_once_give_the_same(self):
        raw = self.bin_with(5, 9, 77, 0)
        for hashes in ({5, 77, 0xAAAA}, {0}, {0xFFFFFFFFFFFFFFFF}, set(range(1000))):
            self.assertEqual(hash_offsets(raw, wanted_hashes(hashes)), hash_offsets(raw, hashes))

    def test_nothing_looked_for_finds_nothing(self):
        self.assertEqual(hash_offsets(self.bin_with(5), set()), [])
        self.assertEqual(hash_offsets(self.bin_with(5), wanted_hashes(set())), [])


class PaddingTests(unittest.TestCase):
    def test_each_kind_is_padded_the_way_its_reader_ignores(self):
        self.assertEqual(len(pad_payload(prop(size=40), 2000)), 2000)
        self.assertEqual(PropBin.parse(pad_payload(prop(size=40), 2000)).objects[0], PropBin.parse(prop(size=40)).objects[0])
        font = ttf(100, 8)
        self.assertEqual(pad_payload(font, 150), font + b"\x00" * 50)
        self.assertEqual(pad_payload(font, 100), font)

    def test_prop_strings_reads_only_real_strings(self):
        data = prop([FONT_SMALL, "DATA/Characters/Turret/Turret.bin"])
        self.assertEqual(sorted(prop_strings(data).values()), sorted([FONT_SMALL, "DATA/Characters/Turret/Turret.bin"]))
        self.assertEqual(prop_strings(b"xx" + struct.pack("<H", 99) + b"assets/not/this.tex"), {})


if __name__ == "__main__":
    unittest.main()


class LayerTests(ModCase):
    def test_every_layer_applies_and_a_later_one_wins(self):
        from injection.wadalign.mods import read_mod_files

        path = self.root / "layers.fantome"
        base = self.root / "base.wad"
        train = self.root / "train.wad"
        make_wad(base, {path_hash("a.tex"): make_frame(b"base a", 3), path_hash("b.tex"): make_frame(b"base b", 3)})
        make_wad(train, {path_hash("b.tex"): make_frame(b"train b", 3)})
        with zipfile.ZipFile(path, "w") as z:
            z.write(base, "WAD/Map11.wad.client")
            z.write(train, "WAD_train/Map11.wad.client")
            z.writestr("META/info.json", json.dumps({"Layers": {"base": {"Priority": 0}, "train": {"Priority": 7}}}))
        files = {f.ph: f.data for f in read_mod_files(path)}
        self.assertEqual(files, {path_hash("a.tex"): b"base a", path_hash("b.tex"): b"train b"})


MAP11_BIN = "data/maps/shipping/map11/map11.bin"


class SubchunkArchiveTests(ModCase):
    def test_archive_decoding_and_copy_lookup_use_each_entry_subchunk_range(self):
        wad = self.final / "Mixed.wad.client"
        prefix, rest = b"short prefix", b"compressed content" * 50
        frame = make_frame(rest)
        stored = prefix + frame
        decoded = prefix + rest
        # Two entries share the same stored bytes. Only the first decodes the frame.
        table = b"".join(struct.pack("<IIQ", len(chunk), size, xx3(chunk))
                         for chunk, size in ((prefix, len(prefix)), (frame, len(rest)), (stored, len(stored))))
        table_hash = path_hash("Mixed.wad.SubChunkTOC")
        header = bytearray(272)
        header[:4] = b"RW\x03\x04"
        struct.pack_into("<I", header, 268, 3)
        off = len(header) + 3 * 32
        rows = struct.pack("<QIIIBBHQ", 1, off, len(stored), len(decoded), 0x24, 0, 0, xx3(stored))
        rows += struct.pack("<QIIIBBHQ", 2, off, len(stored), len(stored), 0x14, 0, 2, xx3(stored))
        rows += struct.pack("<QIIIBBHQ", table_hash, off + len(stored), len(table), len(table), 0, 0, 0, xx3(table))
        wad.write_bytes(header + rows + stored + table)
        package = self.root / "mixed.fantome"
        with zipfile.ZipFile(package, "w") as archive:
            archive.write(wad, "WAD/" + wad.name)
        files = {f.ph: f.data for f in mods_module.read_mod_files(package)}
        self.assertEqual(files, {1: decoded, 2: stored, table_hash: table})
        placer = mods_module.ModPlacer(PatchBuilder(self.final, 11), set(), set(), "mixed")
        candidates = [mods_module.ModFile(wad.name, 3, decoded),
                      mods_module.ModFile(wad.name, 4, decoded[:-1] + b"!")]
        self.assertEqual(placer._game_copies(candidates, [str(wad)]), {3: (str(wad), 1)})


class FolderTests(ModCase):
    def test_an_unpacked_wad_folder_is_read_like_the_archive(self):
        # Files named by their game path, or by its hash (0123456789abcdef.ext)
        font = ttf(6000, 1)
        mod = self.root / "folder.fantome"
        with zipfile.ZipFile(mod, "w") as z:
            z.writestr("META/info.json", "{}")
            z.writestr(f"WAD/bootstrap.windows.wad.client/{FONT_BIG}", font)
            z.writestr(f"WAD/bootstrap.windows.wad.client/{path_hash(FONT_SMALL):016x}.ttf", font)
        files = {f.ph: f for f in mods_module.read_mod_files(mod)}
        self.assertEqual(set(files), {path_hash(FONT_BIG), path_hash(FONT_SMALL)})
        self.assertEqual(files[path_hash(FONT_SMALL)].data, font)
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.add(mod))
        self.assertEqual(self.slot_bytes(b.patch(), "Bootstrap.windows.wad.client", FONT_BIG)[:len(font)], font)


def map_bin() -> bytes:
    """A map BIN: a map skin, and particle definitions most of its size (incompressible)."""
    from injection.wadalign.bintree import STRING as S, BinObject, Field, encode_object, fnv1a, scalar
    from injection.wadalign.mods import VFX_CLASS

    skin = BinObject(fnv1a("Maps/MapSkins/Winter"), fnv1a("MapSkin"),
                     [Field(fnv1a("mMapContainerLink"), scalar(S, "Maps/Winter"))])
    vfx = [BinObject(fnv1a(f"Particles/{i}"), VFX_CLASS, [Field(fnv1a("name"), scalar(S, noise(2500, 40 + i)))])
           for i in range(4)]
    objs = [skin] + vfx
    return PropBin(3, [], [o.class_hash for o in objs], [encode_object(o) for o in objs]).to_bytes()


class MapBinTests(ModCase):
    def test_gamedata_on_the_map_bin_keeps_its_map_skins_and_hosts_its_particles(self):
        from injection.wadalign.bintree import decode_object, fnv1a

        make_wad(self.final / "Maps" / "Shipping" / "Map11.wad.client", {path_hash(MAP11_BIN): make_frame(map_bin(), 3)})
        info = {"Layers": {"base": {"Priority": 0, "GameData": {"version": 1, "modules": [
            {"target": MAP11_BIN, "edits": [{"Maps/MapSkins/Winter": {"mMapContainerLink": "Maps/" + "Normal" * 200}}]}]}}}}
        mod = self.root / "map.fantome"
        with zipfile.ZipFile(mod, "w") as z:
            z.writestr("META/info.json", json.dumps(info))
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.add(mod))
        p = b.patch()

        self.assertEqual([Path(w.game).name for w in p.wads], ["Global.wad.client", "Map11.wad.client"])
        stub = PropBin.parse(self.slot_bytes(p, "Map11.wad.client", MAP11_BIN))
        self.assertTrue(stub.dependencies and all(d.decode() in HOSTS for d in stub.dependencies))
        own = {stub.object_path(i): decode_object(stub.classes[i], stub.objects[i]) for i in range(stub.object_count)}
        skin = own[fnv1a("Maps/MapSkins/Winter")]  # the map skin stays in the map's own slot
        self.assertEqual(skin.fields[0].value.data, ("Maps/" + "Normal" * 200).encode())
        hosted = set()
        for dep in stub.dependencies:
            part = PropBin.parse(self.slot_bytes(p, "Global.wad.client", dep.decode()))
            hosted |= {part.object_path(i) for i in range(part.object_count)}
        self.assertTrue({fnv1a(f"Particles/{i}") for i in range(4)} <= hosted)
        self.assertNotIn(fnv1a("Maps/MapSkins/Winter"), hosted)


class NewFileTests(ModCase):
    def test_a_file_new_to_the_game_is_hosted_and_the_bin_naming_it_points_there(self):
        new_tex = "ASSETS/Characters/Custom/Skin/body.tex"
        unnamed = "ASSETS/Characters/Custom/Skin/unused.tex"
        make_wad(self.final / "Maps" / "Shipping" / "Map11.wad.client",
                 {path_hash(MAP_BIN): make_frame(noise(1500, 9), 3)})
        mod = mod_package(self.root / "custom.fantome", {"Map11.wad.client": {
            MAP_BIN: noisy_prop([new_tex], seed=30),
            new_tex: b"TEX\x00" + noise(3000, 31),
            unnamed: b"TEX\x00" + noise(3000, 32),
        }})
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.add(mod))
        p = b.patch()

        names = self.bin_strings(p, "Map11.wad.client", MAP_BIN)
        self.assertNotIn(new_tex, names)
        host = next(n for n in names if n in HOSTS)
        self.assertEqual(self.slot_bytes(p, "Global.wad.client", host)[:3004], b"TEX\x00" + noise(3000, 31))
        # The file nothing names is left out: nothing could load it
        for w in p.wads:
            for slot in w.slots:
                self.assertNotIn(noise(3000, 32), decompress(slot.data))


class TextureTests(unittest.TestCase):
    def test_a_tex_becomes_the_same_image_as_a_dds_biggest_mipmap_first(self):
        # 8x8 DXT5 with mipmaps: a TEX holds them smallest first (1x1, 2x2, 4x4, 8x8)
        levels = [noise(16, 1), noise(16, 2), noise(16, 3), noise(64, 4)]
        tex = b"TEX\x00" + struct.pack("<HHBBBB", 8, 8, 1, 12, 0, 1) + b"".join(levels)
        dds = tex_as_dds(tex)
        self.assertEqual(dds[:4], b"DDS ")
        height, width, _pitch, _depth, mips = struct.unpack_from("<5I", dds, 12)
        self.assertEqual((width, height, mips), (8, 8, 4))
        self.assertEqual(dds[84:88], b"DXT5")
        self.assertEqual(dds[128:], b"".join(reversed(levels)))

    def test_a_tex_this_does_not_understand_stays_as_it_is(self):
        self.assertIsNone(tex_as_dds(b"TEX\x00" + struct.pack("<HHBBBB", 8, 8, 1, 99, 0, 0) + noise(64, 1)))
        self.assertIsNone(tex_as_dds(b"TEX\x00" + struct.pack("<HHBBBB", 8, 8, 1, 12, 0, 0) + noise(10, 1)))


ATLAS = "ASSETS/UX/Lol/Hud_Atlas.tex"


class InterfaceTextureTests(ModCase):
    """A texture of the interface is named by nothing Rose can point
    elsewhere: it goes in the slot the game has for it, or nowhere."""

    def setUp(self):
        super().setUp()
        # The game's own: 64x64 in DXT5, a byte a pixel
        self.header = b"TEX\x00" + struct.pack("<HHBBBB", 64, 64, 1, 12, 0, 0)
        make_wad(self.final / "UI.wad.client", {path_hash(ATLAS): make_frame(self.header + noise(4096, 70), 3)})

    def placed(self, texture):
        mod = mod_package(self.root / "hud.fantome", {"UI.wad.client": {ATLAS: texture}})
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.add(mod))
        return self.slot_bytes(b.patch(), "UI.wad.client", ATLAS)

    def test_a_texture_the_size_of_its_slot_is_written_there_as_it_is(self):
        """As a DDS (what a padded texture becomes) it would be too long for it"""
        mine = self.header + bytes(2000) + noise(2096, 71)
        self.assertEqual(self.placed(mine), mine)

    def test_an_uncompressed_texture_takes_its_slot_in_the_games_format(self):
        """Four bytes a pixel where the game's is one: the same image in DXT5"""
        pixels = b"".join(bytes([40, 90, 200, 255]) if (i // 8) % 2 else bytes(4) for i in range(64 * 64))
        mine = b"TEX\x00" + struct.pack("<HHBBBB", 64, 64, 1, 20, 0, 0) + pixels
        written = self.placed(mine)
        self.assertEqual(written[:12], self.header)
        self.assertEqual(len(written), 12 + 4096)
        self.assertNotEqual(written[12:], noise(4096, 70))  # the mod's image, not the game's


class RawSlotTests(unittest.TestCase):
    def test_a_file_fills_an_uncompressed_slot_which_keeps_its_checksum(self):
        from injection.wadalign.build import ChunkMaker
        from injection.wadalign.wad import xx3

        game = noise(8192, 1)
        slot = {"type": 0, "csz": len(game), "usz": len(game), "ck": xx3(game), "off": 0}
        mesh = b'3"\x11\x00' + noise(3000, 2)
        out = ChunkMaker().aligned_raw(mesh, slot, "test")
        self.assertEqual(len(out), len(game))
        self.assertEqual(xx3(out), xx3(game))
        self.assertEqual(out[:len(mesh)], mesh)
        self.assertEqual(out[len(mesh):len(mesh) + 1024], bytes(1024))
        with self.assertRaises(ValueError):
            ChunkMaker().aligned_raw(noise(7000, 3), slot, "test")

    def test_a_bank_fills_an_uncompressed_slot_with_its_header_padded(self):
        from injection.wadalign.build import ChunkMaker, wwise_hash
        from injection.wadalign.wad import xx3

        game = noise(8192, 1)
        slot = {"type": 0, "csz": len(game), "usz": len(game), "ck": xx3(game), "off": 0}
        body = noise(3000, 2)
        mine = bank("Ekko_Skin01_SFX_audio", body)
        out = ChunkMaker().aligned_raw_bnk(mine, slot, "ASSETS/Sounds/Ekko_Base_SFX_audio.bnk", "test")
        self.assertEqual((len(out), xx3(out)), (len(game), xx3(game)))
        # One section longer, the rest after it untouched: Wwise skips a header's padding
        self.assertEqual(out[:4], b"BKHD")
        self.assertEqual(8 + struct.unpack_from("<I", out, 4)[0], len(game) - (8 + len(body)))
        self.assertEqual(out[-(8 + len(body)):], mine[-(8 + len(body)):])
        # Under another name, the bank's ID is that name's hash
        self.assertEqual(struct.unpack_from("<I", out, 12)[0], wwise_hash("Ekko_Base_SFX_audio"))
        self.assertEqual(struct.unpack_from("<I", ChunkMaker().aligned_raw_bnk(mine, slot, None, "test"), 12)[0],
                         wwise_hash("Ekko_Skin01_SFX_audio"))
        with self.assertRaises(ValueError):  # no room for a header's padding to hold the solved bytes
            ChunkMaker().aligned_raw_bnk(bank("Ekko_Skin01_SFX_audio", noise(7500, 3)), slot, None, "test")

    def test_only_files_whose_reader_ignores_what_follows_go_raw(self):
        self.assertTrue(raw_slot_takes(b'3"\x11\x00' + noise(100, 1), 10000))
        self.assertTrue(raw_slot_takes(b"r3d2Mesh" + noise(100, 1), 10000))
        for head in (b"PROP", b"BKHD", b"TEX\x00", b"DDS "):
            self.assertFalse(raw_slot_takes(head + noise(100, 1), 10000))
        self.assertFalse(raw_slot_takes(b'3"\x11\x00' + noise(9000, 1), 10000))  # no room after it


EKKO = "Champions/Ekko.wad.client"
SKIN0 = "data/characters/ekko/skins/skin0.bin"
EKKO_BIN = "DATA/Characters/Ekko/Ekko.bin"
GAME_MESH = "ASSETS/Characters/Ekko/Skins/Base/Ekko.skn"
GAME_TEX = "ASSETS/Characters/Ekko/Skins/Base/Ekko_TX_CM.tex"
MOD_MESH = "ASSETS/Custom/Ekko/Ekko.skn"
MOD_TEX = "ASSETS/Custom/Ekko/Ekko_TX_CM.tex"
MOD_DDS = "ASSETS/Custom/Ekko/Big.dds"


def skin_prop(links, strings, seed):
    """A skin BIN linking *links*, whose object names *strings* (path fields, as a skin's mesh and textures)."""
    text = bytes(65 + b % 26 for b in noise(3000, seed))
    fields = struct.pack("<IBH", 0x11112222, 0x10, len(text)) + text
    for i, path in enumerate(strings):
        fields += struct.pack("<IBH", 0x22220000 + i, 0x10, len(path)) + path.encode("latin1")
    pb = PropBin(3, [p.encode("latin1") for p in links], [0x12345678],
                 [struct.pack("<IH", 0x7F000002, 1 + len(strings)) + fields])
    return pb.to_bytes()


class CustomSkinTests(ModCase):
    """A custom skin: copies of the game's files, and the slots its skin frees."""

    def setUp(self):
        super().setUp()
        self.tex = b"TEX\x00" + struct.pack("<HHBBBB", 4, 4, 1, 12, 0, 0) + noise(16, 50)
        make_wad(self.final / EKKO, {
            path_hash(SKIN0): make_frame(skin_prop([EKKO_BIN], [GAME_MESH, GAME_TEX], 41), 3),
            path_hash(EKKO_BIN): make_frame(prop(size=300), 3),
            path_hash(GAME_MESH): ("raw", noise(40000, 51)),  # the game stores some files uncompressed
            path_hash(GAME_TEX): make_frame(self.tex, 3),
        })
        self.mesh = b'3"\x11\x00' + noise(30000, 52)  # bigger than any borrowable slot
        self.big = b"DDS " + noise(30000, 53)
        self.mod = mod_package(self.root / "ekko.fantome", {"Ekko.wad.client": {
            SKIN0: skin_prop([EKKO_BIN], [MOD_MESH, MOD_TEX, MOD_DDS], 40),
            MOD_MESH: self.mesh,
            MOD_TEX: self.tex,  # the game's texture, moved under the mod's folder
            MOD_DDS: self.big,
        }})

    def placed(self):
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.add(self.mod))
        return b.patch()

    def test_a_copy_of_a_game_file_points_at_the_game_s_own(self):
        p = self.placed()
        names = self.bin_strings(p, "Ekko.wad.client", SKIN0)
        self.assertIn(GAME_TEX, names)
        self.assertNotIn(MOD_TEX, names)
        for w in p.wads:
            for slot in w.slots:
                self.assertNotIn(self.tex[12:], slot.data)

    def test_a_file_too_big_to_borrow_takes_the_slot_its_skin_frees_even_uncompressed(self):
        from injection.wadalign.wad import wad_toc_file

        p = self.placed()
        self.assertIn(GAME_MESH, self.bin_strings(p, "Ekko.wad.client", SKIN0))
        wad = next(w for w in p.wads if Path(w.game).name == "Ekko.wad.client")
        off = wad_toc_file(wad.game)[1][path_hash(GAME_MESH)]["off"]
        raw = next(s.data for s in wad.slots if s.off == off)
        self.assertEqual(raw[:len(self.mesh)], self.mesh)  # written as it is: the slot is uncompressed
        # A DDS never goes in an uncompressed slot: its bytes would be followed by others
        self.assertNotIn(self.big[4:100], raw)


GAME_VOICE = "ASSETS/Sounds/Wwise2016/VO/en_US/Characters/Ekko/Skins/Base/Ekko_Base_VO_audio.wpk"


class LanguageWadTests(ModCase):
    """The game keeps a champion's voices in its language's WAD; a mod often
    packs them with the rest. A file goes where the game has its path."""

    def setUp(self):
        super().setUp()
        make_wad(self.final / EKKO, {
            path_hash(SKIN0): make_frame(skin_prop([EKKO_BIN], [GAME_MESH], 41), 3),
            path_hash(EKKO_BIN): make_frame(prop(size=300), 3),
        })
        make_wad(self.final / "Champions" / "Ekko.fr_FR.wad.client", {
            path_hash(GAME_VOICE): ("raw", noise(40000, 61)),  # stored as it is, as the game's packs are
        })
        self.voice = b"r3d2\x01\x00\x00\x00" + noise(30000, 62)

    def test_a_voice_packed_in_the_main_wad_takes_its_slot_in_the_languages(self):
        from injection.wadalign.wad import wad_toc_file

        mod = mod_package(self.root / "ekko.fantome", {"Ekko.wad.client": {
            SKIN0: skin_prop([EKKO_BIN], [GAME_MESH], 40),
            GAME_VOICE: self.voice,
        }})
        b = PatchBuilder(self.final, 11)
        with patch.object(mods_module.log, "warning") as warned:
            self.assertTrue(b.add(mod))
            p = b.patch()
        self.assertEqual([c.args[0] for c in warned.call_args_list if "left out" in c.args[0]], [])
        wad = next(w for w in p.wads if Path(w.game).name == "Ekko.fr_FR.wad.client")
        off = wad_toc_file(wad.game)[1][path_hash(GAME_VOICE)]["off"]
        raw = next(s.data for s in wad.slots if s.off == off)
        self.assertEqual(raw[:len(self.voice)], self.voice)  # at its own path: nothing points elsewhere

    def test_a_path_the_game_has_nowhere_is_still_a_new_file(self):
        mod = mod_package(self.root / "ekko.fantome", {"Ekko.wad.client": {
            SKIN0: skin_prop([EKKO_BIN], [GAME_MESH, MOD_DDS], 40),
            MOD_DDS: b"DDS " + noise(3000, 63),
        }})
        dds = b"DDS " + noise(3000, 63)
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.add(mod))
        p = b.patch()
        # Hosted in a borrowed slot, and the skin pointed there
        self.assertNotIn(MOD_DDS, self.bin_strings(p, "Ekko.wad.client", SKIN0))
        hosted = [decompress(s.data) for w in p.wads if Path(w.game).name == "Global.wad.client" for s in w.slots]
        self.assertTrue(any(data[:len(dds)] == dds for data in hosted))
        self.assertFalse(any(Path(w.game).name == "Ekko.fr_FR.wad.client" for w in p.wads))


class HostOrderTests(unittest.TestCase):
    """Only a few slots hold a file of several MB: who is given one first."""

    def test_what_the_model_shows_comes_before_packs_of_sounds(self):
        texture, mesh = b"DDS " + bytes(4000), b'3"\x11\x00' + bytes(3000)
        voice, animation = b"r3d2\x01\x00\x00\x00" + bytes(9000), b"r3d2anmd" + bytes(2000)
        bank_ = b"BKHD" + bytes(100)
        order = sorted([voice, texture, bank_, animation, mesh], key=_host_order)
        self.assertEqual(order, [bank_, texture, mesh, animation, voice])

    def test_the_biggest_goes_first_among_its_kind(self):
        """It has the fewest slots that hold it"""
        small, big = b"DDS " + bytes(100), b"DDS " + bytes(5000)
        self.assertEqual(sorted([small, big], key=_host_order), [big, small])

    def test_a_pack_of_sounds_is_told_from_an_animation(self):
        self.assertTrue(_is_sound_pack(b"r3d2\x01\x00\x00\x00" + bytes(20)))
        self.assertFalse(_is_sound_pack(b"r3d2anmd" + bytes(20)))
        self.assertFalse(_is_sound_pack(b"r3d2sklt" + bytes(20)))
        self.assertFalse(_is_sound_pack(b"DDS " + bytes(20)))


class MapBinSlotTests(unittest.TestCase):
    """The map's BIN keeps the slots it needs when a skin is placed after the
    mods that edit it: the skin takes every big slot it finds."""

    def builder(self):
        b = object.__new__(PatchBuilder)
        b.map_id, b.plans = 11, None
        b.used_pool, b.used_slots = set(), set()
        b._map_bin_reserved = (set(), set())
        b.map_bin = ("Map11.wad.client", {"off": 0}, b"game's", b"edited")
        b.map_rebuilt = True
        return b

    def placer(self):
        """A placer whose only slot big enough for the BIN is "big"."""
        test = self

        class Placer:
            def __init__(self, builder, used_pool, used_slots, label):
                self.used_pool, self.used_slots, self.chunks = set(used_pool), set(used_slots), []

            def place_hosted(self, wad, ph, slot, data):
                if "big" in self.used_pool:
                    return False
                self.used_pool.add("big")
                self.chunks = [("Global.wad.client", {"off": 1}, data)]
                return True

        return patch.object(mods_module, "ModPlacer", Placer)

    def test_a_skin_placed_after_the_group_leaves_the_bin_its_slot(self):
        b = self.builder()
        with self.placer():
            b.reserve_map_bin()
            self.assertIn("big", b.used_pool)  # a package placed now does not take it
            b.used_pool.add("the skin's")
            b.map_bin = b.map_bin[:3] + (b"edited again by the skin",)
            chunks = b._place_map_bin()
        self.assertEqual([c[2] for c in chunks], [b"edited again by the skin"])
        self.assertEqual(b.used_pool, {"big", "the skin's"})

    def test_without_it_the_skin_takes_the_slot(self):
        b = self.builder()
        with self.placer():
            b.used_pool.add("big")  # the skin was placed first
            self.assertIsNone(b._place_map_bin())

    def test_a_bin_nothing_edits_keeps_no_slot(self):
        b = self.builder()
        b.map_bin = b.map_bin[:3] + (b"game's",)
        with self.placer():
            b.reserve_map_bin()
        self.assertEqual(b.used_pool, set())


GAME_EVENTS = "ASSETS/Sounds/Wwise2016/SFX/Characters/Ekko/Skins/Base/Ekko_Base_SFX_events.bnk"
GAME_EMPTY = "ASSETS/Sounds/Wwise2016/VO/en_US/Characters/Ekko/Skins/Base/Ekko_Base_VO_audio.bnk"
MOD_EVENTS = "ASSETS/Custom/Sounds/Ekko_Base_SFX_events.bnk"
MOD_EMPTY = "ASSETS/Custom/Sounds/Ekko_Base_VO_audio.bnk"


def bank(stem: str, body: bytes = b"", language: int = 1) -> bytes:
    """A Wwise bank named *stem* (its ID is the name's hash, as the game's are) holding *body*."""
    from injection.wadalign.build import wwise_hash

    header = struct.pack("<III", 0x91, wwise_hash(stem), language) + bytes(28)
    data = b"BKHD" + struct.pack("<I", len(header)) + header
    return data + (b"DATA" + struct.pack("<I", len(body)) + body if body else b"")


class BankTests(ModCase):
    """A custom skin's sound banks: the game loads a bank by its file's name."""

    def setUp(self):
        super().setUp()
        make_wad(self.final / EKKO, {
            path_hash(SKIN0): make_frame(skin_prop([EKKO_BIN], [GAME_EVENTS, GAME_EMPTY], 41), 3),
            path_hash(EKKO_BIN): make_frame(prop(size=300), 3),
            path_hash(GAME_EVENTS): make_frame(bank("Ekko_Base_SFX_events", noise(6000, 80)), 3),
        })
        make_wad(self.final / "Champions" / "Ekko.fr_FR.wad.client", {
            path_hash(GAME_EMPTY): ("raw", bank("Ekko_Base_VO_audio", language=2)),  # too small to ever write
        })
        self.events = bank("Ekko_Base_SFX_events", noise(3000, 81))
        self.mod = mod_package(self.root / "ekko.fantome", {"Ekko.wad.client": {
            SKIN0: skin_prop([EKKO_BIN], [MOD_EVENTS, MOD_EMPTY], 40),
            MOD_EVENTS: self.events,
            MOD_EMPTY: bank("Ekko_Base_VO_audio", language=1),  # the same empty bank, made for another language
        }})

    def test_a_bank_takes_the_slot_of_the_same_name_its_skin_frees_never_another_kind_s(self):
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.add(self.mod))
        p = b.patch()

        names = self.bin_strings(p, "Ekko.wad.client", SKIN0)
        self.assertIn(GAME_EVENTS, names)
        self.assertNotIn(MOD_EVENTS, names)
        placed = self.slot_bytes(p, "Ekko.wad.client", GAME_EVENTS)
        self.assertEqual(placed[:4], b"BKHD")
        self.assertEqual(placed[-3008:], self.events[-3008:])  # its content, after a header padded to the slot
        for w in p.wads:
            if Path(w.game).name == "Global.wad.client":
                for slot in w.slots:
                    self.assertNotEqual(decompress(slot.data)[:4], b"BKHD")

    def test_an_audio_bank_goes_to_another_skin_s_audio_slot_never_to_a_slot_of_another_kind(self):
        from injection.wadalign.build import wwise_hash
        from injection.wadalign.wad import wad_toc_file

        game_audio = "ASSETS/Sounds/Wwise2016/SFX/Characters/Ekko/Skins/Base/Ekko_Base_SFX_audio.bnk"
        other_audio = "ASSETS/Sounds/Wwise2016/SFX/Characters/Ekko/Skins/Skin01/Ekko_Skin01_SFX_audio.bnk"
        mod_audio = "ASSETS/Custom/Sounds/Ekko_Base_SFX_audio.bnk"
        make_wad(self.final / EKKO, {
            path_hash(SKIN0): make_frame(skin_prop([EKKO_BIN], [game_audio], 41), 3),
            path_hash(EKKO_BIN): make_frame(prop(size=300), 3),
            path_hash("data/characters/ekko/skins/skin1.bin"): make_frame(skin_prop([EKKO_BIN], [other_audio], 42), 3),
            path_hash(game_audio): ("raw", bank("Ekko_Base_SFX_audio", noise(9000, 82))),  # its own size: no room
            path_hash(other_audio): ("raw", bank("Ekko_Skin01_SFX_audio", noise(30000, 83))),
        })
        mine = bank("Ekko_Base_SFX_audio", noise(9000, 84))
        mod = mod_package(self.root / "audio.fantome", {"Ekko.wad.client": {
            SKIN0: skin_prop([EKKO_BIN], [mod_audio], 40), mod_audio: mine}})
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.add(mod))
        p = b.patch()

        self.assertIn(other_audio, self.bin_strings(p, "Ekko.wad.client", SKIN0))
        wad = next(w for w in p.wads if Path(w.game).name == "Ekko.wad.client")
        off = wad_toc_file(wad.game)[1][path_hash(other_audio)]["off"]
        raw = next(s.data for s in wad.slots if s.off == off)
        self.assertEqual(raw[-9008:], mine[-9008:])  # written as it is, its header padded
        self.assertEqual(struct.unpack_from("<I", raw, 12)[0], wwise_hash("Ekko_Skin01_SFX_audio"))
        for w in p.wads:  # nowhere else: a bank outside a bank slot plays nothing
            for slot in w.slots:
                if not (Path(w.game).name == "Ekko.wad.client" and slot.off == off):
                    self.assertNotIn(mine[-200:], slot.data)

    def test_an_empty_bank_at_its_own_path_is_the_game_s_own_and_is_not_written(self):
        # An announcer made for another language ships it: its 48 raw bytes can never be written
        mod = mod_package(self.root / "own.fantome", {
            "Ekko.wad.client": {SKIN0: skin_prop([EKKO_BIN], [GAME_EVENTS, GAME_EMPTY], 44)},
            "Ekko.fr_FR.wad.client": {GAME_EMPTY: bank("Ekko_Base_VO_audio", language=1)},
        })
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.add(mod))
        self.assertNotIn("Ekko.fr_FR.wad.client", [Path(w.game).name for w in b.patch().wads])

    def test_a_bank_holding_nothing_is_the_game_s_own_of_the_same_id(self):
        self.assertTrue(mods_module._same_empty_bank(bank("A_audio", language=1), bank("A_audio", language=2)))
        self.assertFalse(mods_module._same_empty_bank(bank("A_audio"), bank("B_audio")))
        self.assertFalse(mods_module._same_empty_bank(bank("A_audio", b"xxxx"), bank("A_audio", b"yyyy")))
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.add(self.mod))
        names = self.bin_strings(b.patch(), "Ekko.wad.client", SKIN0)
        self.assertIn(GAME_EMPTY, names)
        self.assertNotIn(MOD_EMPTY, names)


F_DEFAULT = "ASSETS/UX/Fonts/Spiegel-Regular.otf"
F_JA = "ASSETS/UX/Fonts/SpiegelJa-Regular.ttf"
F_KO = "ASSETS/UX/Fonts/UttumDotum.ttf"
F_FR = "ASSETS/UX/Fonts/SpiegelFr-Regular.ttf"
F_FALLBACK = "ASSETS/UX/Fonts/arialuni.ttf"


def fonts_bin() -> bytes:
    """The game's description of its fonts: a font type with a default font and
    one per language, and a family naming a font some languages also use."""
    from injection.wadalign.bintree import EMBED, LIST2, STRING, BinObject, Field, Struct, Value, encode_object, fnv1a

    def entry(font, locale=None):
        fields = [Field(fnv1a("localeName"), Value(STRING, locale.encode()))] if locale else []
        fields.append(Field(fnv1a("mFontFilePath"), Value(STRING, font.encode())))
        return Value(EMBED, Struct(fnv1a("FontLocaleType"), fields))
    font_type = BinObject(1, fnv1a("FontType"), [Field(fnv1a("localeTypes"), Value(LIST2, (EMBED, [
        entry(F_DEFAULT), entry(F_JA, "ja_jp"), entry(F_KO, "ko_kr"), entry(F_FR, "fr_fr"), entry(F_FALLBACK, "zh_cn"),
    ])))])
    family = BinObject(2, fnv1a("FontFamily"), [Field(fnv1a("FilePath"), Value(STRING, F_FALLBACK.encode()))])
    pb = PropBin(3, [], [o.class_hash for o in (font_type, family)], [encode_object(o) for o in (font_type, family)])
    return pb.to_bytes()


class FontHostTests(ModCase):
    """The fonts of languages the client is not in lend their slots (several MB each in the game)."""

    def setUp(self):
        super().setUp()
        fonts = {
            path_hash("ux/fonts"): make_frame(fonts_bin(), 3),
            path_hash(F_DEFAULT): make_frame(noise(900, 60), 3),
            path_hash(F_JA): make_frame(noise(50000, 61), 3),
            path_hash(F_KO): make_frame(noise(45000, 62), 3),
            path_hash(F_FR): make_frame(noise(60000, 63), 3),
            path_hash(F_FALLBACK): make_frame(noise(70000, 64), 3),
        }
        make_wad(self.final / "UI.wad.client", fonts)
        make_wad(self.final / "UI.fr_FR.wad.client", {path_hash("x.txt"): make_frame(noise(300, 65), 3)})
        fonts[path_hash(F_KO)] = make_frame(noise(45000, 66), 3)  # this copy differs from UI.wad's
        fonts[path_hash(FONT_SMALL)] = make_frame(noise(3000, 2), 3)
        fonts[path_hash(FONT_BIG)] = make_frame(noise(9000, 3), 3)
        fonts[path_hash(FONT_CONFIG)] = make_frame(noisy_prop([FONT_SMALL, FONT_BIG], seed=11), 3)
        make_wad(self.final / "Bootstrap.windows.wad.client", fonts)

    def test_only_fonts_no_default_family_or_client_language_names_are_other_languages(self):
        self.assertEqual(mods_module.other_language_fonts(fonts_bin(), {"fr_fr"}), sorted([F_JA, F_KO]))
        self.assertEqual(mods_module.other_language_fonts(fonts_bin(), {"ja_jp"}), sorted([F_FR, F_KO]))

    def test_a_big_file_goes_in_such_a_font_s_slot_in_both_wads_shipping_it(self):
        mesh = b'3"\x11\x00' + noise(40000, 70)  # bigger than any slot of Global
        new_mesh = "ASSETS/Characters/Custom/Skin/body.skn"
        make_wad(self.final / "Maps" / "Shipping" / "Map11.wad.client",
                 {path_hash(MAP_BIN): make_frame(noise(1500, 9), 3)})
        mod = mod_package(self.root / "custom.fantome", {"Map11.wad.client": {
            MAP_BIN: noisy_prop([new_mesh], seed=30), new_mesh: mesh}})
        b = PatchBuilder(self.final, 11)
        self.assertEqual(b.client_locales(), {"fr_fr"})
        # The Korean font's two copies differ: only the Japanese one is borrowed
        self.assertEqual([row[0] for row in b.host_pool().slots if row[0].endswith((".ttf", ".otf"))], [F_JA])
        self.assertTrue(b.add(mod))
        p = b.patch()

        names = set(prop_strings(self.slot_bytes(p, "Map11.wad.client", MAP_BIN)).values())
        for host in [n for n in names if n in HOSTS]:
            names |= set(prop_strings(self.slot_bytes(p, "Global.wad.client", host)).values())
        self.assertIn(F_JA, names)
        for wad in ("UI.wad.client", "Bootstrap.windows.wad.client"):
            self.assertEqual(self.slot_bytes(p, wad, F_JA)[:len(mesh)], mesh)

    def test_a_font_slot_whose_twin_another_mod_wrote_is_not_borrowed(self):
        # A font mod replaces that font in one of the two WADs: both copies go together or not at all
        mesh = b'3"\x11\x00' + noise(40000, 70)
        new_mesh = "ASSETS/Characters/Custom/Skin/body.skn"
        make_wad(self.final / "Maps" / "Shipping" / "Map11.wad.client",
                 {path_hash(MAP_BIN): make_frame(noise(1500, 9), 3)})
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.add(mod_package(self.root / "font.fantome",
                                          {"Bootstrap.windows.wad.client": {F_JA: ttf(30000, 71)}})))
        b.add(mod_package(self.root / "custom.fantome", {"Map11.wad.client": {
            MAP_BIN: noisy_prop([new_mesh], seed=30), new_mesh: mesh}}))
        p = b.patch()  # two chunks on one slot would not pass
        self.assertEqual(self.slot_bytes(p, "Bootstrap.windows.wad.client", F_JA)[:30000], ttf(30000, 71))
        self.assertNotIn("UI.wad.client", [Path(w.game).name for w in p.wads])


class GroupTests(ModCase):
    """The mods every game shares are placed one by one, each from its own
    kept placement: selecting or deselecting one places nothing again."""

    def setUp(self):
        super().setUp()
        self.plans = self.root / "plans"
        self.font = mod_package(self.root / "font.fantome", {"Bootstrap.windows.wad.client": {FONT_BIG: ttf(6000, 1)}})
        self.rift = mod_package(self.root / "rift.fantome", {"Map11.wad.client": {MAP_BIN: prop(size=5000)}})

    def build(self, packages):
        b = PatchBuilder(self.final, 11, plan_dir=self.plans)
        self.assertEqual(b.add_base(packages), [True] * len(packages))
        return b, {Path(w.game).name: [(s.off, s.data) for s in w.slots] for w in b.patch().wads}

    def placing_nothing(self):
        return patch.object(mods_module.ModPlacer, "place", side_effect=AssertionError("placed again"))

    def test_the_same_selection_is_read_back(self):
        _b, first = self.build([self.font, self.rift])
        with self.placing_nothing():
            b, again = self.build([self.font, self.rift])
        self.assertEqual(again, first)
        self.assertEqual(sorted(b.skins), ["font.fantome", "rift.fantome"])

    def test_the_order_they_are_given_in_changes_nothing(self):
        _b, first = self.build([self.font, self.rift])
        with self.placing_nothing():
            _b, again = self.build([self.rift, self.font])
        self.assertEqual(again, first)

    def test_deselecting_one_places_nothing_again(self):
        _b, both = self.build([self.font, self.rift])
        with self.placing_nothing():
            _b, font_only = self.build([self.font])
            _b, rift_only = self.build([self.rift])
        self.assertEqual(sorted(font_only), ["Bootstrap.windows.wad.client"])
        self.assertIn("Map11.wad.client", rift_only)
        # Each writes what it wrote with the other
        for alone in (font_only, rift_only):
            for name, slots in alone.items():
                self.assertEqual([s for s in both[name] if s in slots], slots)

    def test_selecting_another_keeps_the_placements_of_those_that_were(self):
        _b, font_only = self.build([self.font])
        placed = []
        real = mods_module.ModPlacer.place

        def place(placer, files):
            placed.append(placer.label)
            return real(placer, files)

        with patch.object(mods_module.ModPlacer, "place", place):
            _b, both = self.build([self.font, self.rift])
        self.assertEqual(placed, ["rift.fantome"])  # the font is read back
        for name, slots in font_only.items():
            self.assertEqual(both[name], slots)

    def test_kept_placements_alone_build_what_was_placed_before_and_nothing_else(self):
        """The patch ready before a build of seconds: a package is read back or left out"""
        _b, font_only = self.build([self.font])
        with self.placing_nothing():
            b = PatchBuilder(self.final, 11, plan_dir=self.plans)
            self.assertTrue(b.add_kept(self.font))
            self.assertFalse(b.add_kept(self.rift))  # never placed: not placed now
            self.assertFalse(b.kept_only)
        self.assertEqual(b.skins, ["font.fantome"])
        self.assertEqual({Path(w.game).name: [(s.off, s.data) for s in w.slots] for w in b.patch().wads}, font_only)

    def test_a_kept_placement_whose_slots_are_taken_leaves_the_patch_as_it_was(self):
        _b, _both = self.build([self.font, self.rift])
        b = PatchBuilder(self.final, 11, plan_dir=self.plans)
        self.assertTrue(b.add_kept(self.rift))
        before = (set(b.used_pool), set(b.used_slots), list(b.skins), b.map_bin)
        taken = PatchBuilder(self.final, 11, plan_dir=self.plans)
        taken.add_kept(self.font)
        b.used_slots |= taken.used_slots  # another package holds the font's slots
        b.used_pool |= taken.used_pool
        with self.placing_nothing():
            self.assertFalse(b.add_kept(self.font))
        self.assertEqual((b.used_pool - taken.used_pool, b.used_slots - taken.used_slots, b.skins, b.map_bin),
                         (before[0] - taken.used_pool, before[1] - taken.used_slots, before[2], before[3]))

    def test_the_shared_slots_have_two_sides_so_placements_made_apart_do_not_meet(self):
        hosts = [f"assets/ux/tft/side_{i}.tex" for i in range(24)]
        make_wad(self.final / "Global.wad.client", {path_hash(p): make_frame(noise(20000, i), 3) for i, p in enumerate(hosts)})
        (self.root / "host_slots.json").write_text(json.dumps({"slots": hosts}))
        pool = PatchBuilder(self.final, 11).host_pool()
        taken = {side: [ph for _p, ph, _e, _w in pool.candidates(100, 100, lambda w, ph: True, side=side)]
                 for side in (0, 1)}
        own = {side: [ph for ph in taken[side] if (ph >> 3) & 1 == side] for side in (0, 1)}
        self.assertTrue(own[0] and own[1], "the test's slots are on both sides")
        for side in (0, 1):
            self.assertEqual(taken[side][:len(own[side])], own[side])  # its own side first
            self.assertEqual(len(taken[side]), len(hosts))  # then the other's, when its own has none left
        self.assertFalse(set(own[0]) & set(own[1]))


def dds_dxt5(size: int, seed: int) -> bytes:
    """A DXT5 DDS of size x size with every mipmap down to 1x1."""
    levels, w = [], size
    while True:
        levels.append(max(1, (w + 3) // 4) ** 2 * 16)
        if w == 1:
            break
        w //= 2
    header = bytearray(128)
    header[:4] = b"DDS "
    struct.pack_into("<7I", header, 4, 124, 0x1 | 0x2 | 0x4 | 0x1000 | 0x20000 | 0x80000, size, size, levels[0], 0, len(levels))
    struct.pack_into("<II4s", header, 76, 32, 0x4, b"DXT5")
    struct.pack_into("<I", header, 108, 0x1000 | 0x400008)
    return bytes(header) + noise(sum(levels), seed)


class SmallerTextureTests(ModCase):
    """A texture too big for every slot that could take it goes in at a
    smaller size (its largest mipmaps left out) rather than not at all."""

    def test_the_sizes_down_keep_the_smaller_mipmaps_as_they_are(self):
        from injection.wadalign.mods import smaller_textures

        dds = dds_dxt5(64, 3)
        sizes = list(smaller_textures(dds))
        self.assertEqual([(w, h) for _d, w, h in sizes], [(32, 32), (16, 16), (8, 8), (4, 4), (2, 2), (1, 1)])
        first = sizes[0][0]
        self.assertEqual(struct.unpack_from("<II", first, 12), (32, 32))
        self.assertEqual(struct.unpack_from("<I", first, 28)[0], 6)  # mipmaps
        self.assertEqual(first[128:], dds[128 + 4096:])  # the 64x64 level left out, the rest as it was
        self.assertEqual(list(smaller_textures(b"not a texture")), [])

    def test_one_too_big_for_its_own_slot_goes_in_smaller(self):
        lonely = "assets/ux/textures/glow.dds"
        make_wad(self.final / "Bootstrap.windows.wad.client", {
            path_hash(lonely): make_frame(noise(3000, 5), 3),
            path_hash(FONT_CONFIG): make_frame(noisy_prop([FONT_BIG], seed=12), 3),
        })
        mod = mod_package(self.root / "glow.fantome", {"Bootstrap.windows.wad.client": {lonely: dds_dxt5(64, 4)}})
        b = PatchBuilder(self.final, 11)
        with self.assertLogs("tracer", level="INFO") as logs:
            self.assertTrue(b.add(mod))
        self.assertNotIn("left out", "\n".join(logs.output))
        written = self.slot_bytes(b.patch(), "Bootstrap.windows.wad.client", lonely)
        self.assertEqual(struct.unpack_from("<II", written, 12), (32, 32))


class UnusedChampionFileTests(ModCase):
    """A champion's file that no BIN of the game uses, by name or by hash, is
    not a missing part when it does not fit: the game never loads it."""

    LONELY = "assets/characters/testchamp/skins/base/particles/unused.dds"

    def build(self, named_by_hash: bool):
        from injection.wadalign.bintree import FILE, BinObject, Field, encode_object, fnv1a, scalar

        files = {path_hash(self.LONELY): make_frame(noise(200, 6), 3)}
        if named_by_hash:
            obj = BinObject(fnv1a("Characters/Testchamp/Skins/Skin0/Particles/Glow"), fnv1a("Emitter"),
                            [Field(fnv1a("texture"), scalar(FILE, path_hash(self.LONELY)))])
            bin_ = PropBin(3, [], [obj.class_hash], [encode_object(obj)]).to_bytes()
            files[path_hash("data/characters/testchamp/skins/skin0.bin")] = make_frame(bin_, 3)
        make_wad(self.final / "Champions" / "Testchamp.wad.client", files)
        mod = mod_package(self.root / "champ.fantome",
                          {"Testchamp.wad.client": {self.LONELY: b"\x00\x01" + noise(3000, 7)}})
        with self.assertLogs("tracer", level="DEBUG") as logs:
            PatchBuilder(self.final, 11).add(mod)
        warnings = [line for line in logs.output if line.startswith("WARNING") and "left out" in line]
        return warnings, "\n".join(logs.output)

    def test_a_file_the_game_uses_nowhere_is_not_told_missing(self):
        warnings, logs = self.build(named_by_hash=False)
        self.assertEqual(warnings, [])
        self.assertIn("the game uses it nowhere", logs)

    def test_one_a_game_bin_names_by_hash_still_is(self):
        warnings, _logs = self.build(named_by_hash=True)
        self.assertEqual(len(warnings), 1)


SCENE = "data/maps/mapgeometry/map11/winter.mapgeo"
SCENE_SWIFT = "data/maps/mapgeometry/map11/winter_swiftplay.mapgeo"


class SharedDataTests(ModCase):
    """Two entries of a WAD can share one copy of their data (the winter map's
    scenery, under its two map skins). Writing it changes both: it is written
    when the package replaces every one of them with the same bytes."""

    def setUp(self):
        super().setUp()
        # Map11 with the two scenery entries pointing at one chunk
        chunk = make_frame(noise(30000, 21), 3)
        map_bin = make_frame(noise(1500, 9), 3)
        entries = [(path_hash(MAP_BIN), map_bin), (path_hash(SCENE), chunk), (path_hash(SCENE_SWIFT), None)]
        head = bytearray(272)
        head[:4] = b"RW\x03\x04"
        struct.pack_into("<I", head, 268, len(entries))
        toc, data, off, at = bytearray(), bytearray(), 272 + 32 * len(entries), {}
        for ph, c in entries:
            if c is None:  # shares the previous entry's data
                toc += struct.pack("<QIIIBBHQ", ph, *at[path_hash(SCENE)])
                continue
            from injection.wadalign.wad import xx3
            at[ph] = (off, len(c), len(decompress(c)), 3, 0, 0, xx3(c))
            toc += struct.pack("<QIIIBBHQ", ph, *at[ph])
            data += c
            off += len(c)
        (self.final / "Maps" / "Shipping" / "Map11.wad.client").write_bytes(bytes(head) + bytes(toc) + bytes(data))
        self.scenery = b"normal map " * 2000

    def build(self, files):
        mod = mod_package(self.root / "scenery.fantome", {"Map11.wad.client": files})
        b = PatchBuilder(self.final, 11)
        with self.assertLogs("tracer", level="DEBUG") as logs:
            placed = b.add(mod)
        return placed, b.patch(), "\n".join(logs.output)

    def test_data_every_sharer_gets_the_same_bytes_of_is_written_once(self):
        placed, patch_, logs = self.build({SCENE: self.scenery, SCENE_SWIFT: self.scenery})
        self.assertTrue(placed)
        self.assertNotIn("left out", logs)
        (wad,) = [w for w in patch_.wads if Path(w.game).name == "Map11.wad.client"]
        self.assertEqual(len(wad.slots), 1)  # one copy, as the game has
        self.assertEqual(decompress(wad.slots[0].data)[:len(self.scenery)], self.scenery)

    def test_data_another_entry_keeps_is_not_written(self):
        """Only one of the two replaced: writing the data would change the other"""
        placed, patch_, logs = self.build({SCENE: self.scenery})
        self.assertIn("left out", logs)
        self.assertEqual([w for w in patch_.wads if Path(w.game).name == "Map11.wad.client"], [])

    def test_sharers_asked_for_different_bytes_are_not_written(self):
        placed, patch_, logs = self.build({SCENE: self.scenery, SCENE_SWIFT: b"winter " * 2000})
        self.assertIn("left out", logs)
        self.assertEqual([w for w in patch_.wads if Path(w.game).name == "Map11.wad.client"], [])


class PlanTests(ModCase):
    """A package's placement is kept and reused while the game is the same."""

    def build(self, mod, plans):
        b = PatchBuilder(self.final, 11, plan_dir=plans)
        self.assertTrue(b.add(mod))
        return b.patch()

    def test_a_placement_the_map_played_no_part_in_is_kept_for_every_map(self):
        # The first game on another map found no plan and placed every package again
        plans = self.root / "plans"
        font = mod_package(self.root / "font.fantome", {"Bootstrap.windows.wad.client": {FONT_BIG: ttf(6000, 1)}})
        on_rift = self.build(font, plans)
        with patch.object(mods_module.ModPlacer, "place", side_effect=AssertionError("placed again")):
            b = PatchBuilder(self.final, 12, plan_dir=plans)
            self.assertTrue(b.add(font))
        self.assertEqual([(w.game, [s.data for s in w.slots]) for w in b.patch().wads],
                         [(w.game, [s.data for s in w.slots]) for w in on_rift.wads])

    def test_a_placement_that_used_the_map_is_kept_for_that_map_only(self):
        plans = self.root / "plans"
        rift = mod_package(self.root / "rift.fantome", {"Map11.wad.client": {MAP_BIN: prop(size=300)}})
        self.build(rift, plans)
        b = PatchBuilder(self.final, 12, plan_dir=plans)
        self.assertTrue(b.add(rift))
        self.assertEqual(b.patch().wads, [])  # placed anew for map 12: nothing of it is for that map

    def small_patch(self, changed=None):
        """The game gets a small patch: Bootstrap has one more file (its slots move), and *changed* differs."""
        import os
        import time
        boot = self.final / "Bootstrap.windows.wad.client"
        files = {
            path_hash(FONT_SMALL): make_frame(noise(3000, 2), 3),
            path_hash(FONT_BIG): make_frame(noise(9000, 3), 3),
            path_hash(FONT_CONFIG): make_frame(noisy_prop([FONT_SMALL, FONT_BIG], seed=11), 3),
            path_hash("assets/ux/fonts/another.ttf"): make_frame(noise(700, 8), 3),
        }
        if changed:
            files[path_hash(changed)] = make_frame(noise(9000, 77), 3)
        make_wad(boot, files)
        os.utime(boot, ns=(time.time_ns(), time.time_ns() + 10**9))

    def slots_of(self, patch_):
        return [(Path(w.game).name, [s.data for s in w.slots]) for w in patch_.wads]

    def test_a_small_patch_that_leaves_its_slots_alone_keeps_the_placement(self):
        """A mod is not refreshed at every small patch of the game: only when
        a file it writes changed. Its slots are found again where they moved."""
        import injection.wadalign.plans as plans_module
        from injection.wadalign.wad import wad_toc_file

        plans = self.root / "plans"
        boot = self.final / "Bootstrap.windows.wad.client"
        font = mod_package(self.root / "font.fantome", {"Bootstrap.windows.wad.client": {FONT_BIG: ttf(6000, 1)}})
        first = self.build(font, plans)
        was_at = wad_toc_file(str(boot))[1][path_hash(FONT_BIG)]["off"]
        self.small_patch()
        now_at = wad_toc_file(str(boot))[1][path_hash(FONT_BIG)]["off"]
        self.assertNotEqual(now_at, was_at, "the patch moved the slot")
        for session in ("the same session", "a new one"):
            with self.subTest(session), \
                    patch.object(mods_module.ModPlacer, "place", side_effect=AssertionError("placed anew")):
                b = PatchBuilder(self.final, 11, plan_dir=plans)
                key = plans_module.package_keys(font, 11)[-1]
                self.assertTrue(b.plans.is_current(key, b.game_index().toc_id))  # no refresh asked
                self.assertTrue(b.add(font))
                again = b.patch()
                self.assertEqual(self.slots_of(again), self.slots_of(first))
                self.assertEqual([s.off for w in again.wads for s in w.slots], [now_at])
            plans_module._CACHES.clear()

    def test_a_small_patch_to_a_file_it_writes_drops_the_placement(self):
        import injection.wadalign.plans as plans_module

        plans = self.root / "plans"
        font = mod_package(self.root / "font.fantome", {"Bootstrap.windows.wad.client": {FONT_BIG: ttf(6000, 1)}})
        first = self.build(font, plans)
        self.small_patch(changed=FONT_BIG)
        plans_module._CACHES.clear()
        b = PatchBuilder(self.final, 11, plan_dir=plans)
        self.assertFalse(b.plans.is_current(plans_module.package_keys(font, 11)[-1], b.game_index().toc_id))
        self.assertTrue(b.add(font))  # placed anew, on the file as it is now
        self.assertNotEqual(self.slots_of(b.patch()), self.slots_of(first))

    def test_a_new_game_version_drops_every_placement(self):
        import injection.wadalign.plans as plans_module

        plans = self.root / "plans"
        font = mod_package(self.root / "font.fantome", {"Bootstrap.windows.wad.client": {FONT_BIG: ttf(6000, 1)}})
        with patch.object(plans_module, "game_version", return_value="16.24"):
            self.build(font, plans)
            b = PatchBuilder(self.final, 11, plan_dir=plans)
            key = plans_module.package_keys(font, 11)[-1]
            self.assertTrue(b.plans.is_current(key, b.game_index().toc_id))
        plans_module._CACHES.clear()
        with patch.object(plans_module, "game_version", return_value="16.25"):
            b = PatchBuilder(self.final, 11, plan_dir=plans)
            self.assertFalse(b.plans.is_current(key, b.game_index().toc_id))
            self.assertIsNone(b.plans.get(key, b.game_index().toc_id))

    def test_a_package_with_nothing_kept_is_tried_again_when_its_wad_changes(self):
        import injection.wadalign.plans as plans_module

        boot = str(self.final / "Bootstrap.windows.wad.client")
        cache = plans_module.PlanCache(self.root / "plans", self.final)
        toc_id = PatchBuilder(self.final, 11).game_index().toc_id
        cache.mark_done("nothing-kept", {boot: toc_id(boot)})
        self.assertTrue(cache.is_current("nothing-kept", toc_id))
        self.small_patch()
        self.assertFalse(cache.is_current("nothing-kept", toc_id))

    def test_a_placement_that_keeps_the_maps_bin_does_not_outlive_the_maps_wad(self):
        """The BIN it keeps was made from the game's: not after that changed"""
        import os
        import time
        import injection.wadalign.plans as plans_module

        map_wad = self.final / "Maps" / "Shipping" / "Map11.wad.client"
        boot = str(self.final / "Bootstrap.windows.wad.client")
        toc_id = PatchBuilder(self.final, 11).game_index().toc_id
        cache = plans_module.PlanCache(self.root / "plans", self.final)
        tables = {boot: toc_id(boot), str(map_wad): toc_id(str(map_wad))}
        for key, meta, attachment in (("edits-the-bin", {"map_wad": "Maps/Shipping/Map11.wad.client"}, b"the BIN"),
                                      ("leaves-it", {}, b"")):
            cache.put(key, plans_module.Plan([], set(), set(), dict(tables), meta, attachment))
            self.assertTrue(cache.is_current(key, toc_id))
        make_wad(map_wad, {path_hash(MAP_BIN): make_frame(noise(1500, 9), 3),
                           path_hash("data/maps/another.bin"): make_frame(noise(300, 5), 3)})
        os.utime(map_wad, ns=(time.time_ns(), time.time_ns() + 10**9))
        for cache in (cache, plans_module.PlanCache(self.root / "plans", self.final)):  # from memory, from disk
            self.assertFalse(cache.is_current("edits-the-bin", toc_id))
            self.assertTrue(cache.is_current("leaves-it", toc_id))  # it writes no slot of that WAD

    def test_a_kept_placement_gives_the_same_patch_and_a_game_update_drops_it(self):
        import injection.wadalign.plans as plans_module

        plans = self.root / "plans"
        mod = mod_package(self.root / "font.fantome",
                          {"Bootstrap.windows.wad.client": {FONT_SMALL: self.font, FONT_BIG: self.font}})
        first = self.build(mod, plans)
        self.assertEqual(len(list(plans.glob("*.plan"))), 1)
        plans_module._CACHES.clear()  # a new session: read from disk
        with patch.object(mods_module.ModPlacer, "place", side_effect=AssertionError("placed anew")):
            again = self.build(mod, plans)
        self.assertEqual([(w.game, [(s.off, s.data) for s in w.slots]) for w in again.wads],
                         [(w.game, [(s.off, s.data) for s in w.slots]) for w in first.wads])

        # The game updates: the kept placement no longer applies, the package is placed anew
        import os
        import time
        boot = self.final / "Bootstrap.windows.wad.client"
        os.utime(boot, ns=(time.time_ns(), time.time_ns() + 10**9))
        make_wad(boot, {
            path_hash(FONT_SMALL): make_frame(noise(3000, 2), 3),
            path_hash(FONT_BIG): make_frame(noise(9001, 3), 3),
            path_hash(FONT_CONFIG): make_frame(noisy_prop([FONT_SMALL, FONT_BIG], seed=11), 3),
        })
        updated = self.build(mod, plans)
        self.assertTrue(updated.wads)
        self.assertNotEqual([s.data for w in updated.wads for s in w.slots],
                            [s.data for w in first.wads for s in w.slots])
