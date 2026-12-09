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
from injection.wadalign.mods import pad_payload, prop_strings
from injection.wadalign.propbin import PropBin
from injection.wadalign.wad import decompress, holds_patch, make_frame, path_hash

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

    def test_two_mods_never_take_the_same_borrowed_slot(self):
        make_wad(self.final / "Maps" / "Shipping" / "Map12.wad.client", {path_hash(MAP_BIN): make_frame(noise(1500, 10), 3)})
        b = PatchBuilder(self.final, 11)
        self.assertTrue(b.add(mod_package(self.root / "a.fantome", {"Map11.wad.client": {MAP_BIN: prop(size=5000)}})))
        hosts_taken = set(b.used_pool)
        self.assertTrue(b.add(mod_package(self.root / "b.fantome", {"Map12.wad.client": {MAP_BIN: prop(size=5000)}})))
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
