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
from injection.wadalign.wad import decompress, holds_patch, make_frame, path_hash, xx3


def make_wad(path: Path, files):
    """A WAD v3 archive at *path* holding *files* ({path hash: stored chunk})."""
    path.parent.mkdir(parents=True, exist_ok=True)
    head = bytearray(272)
    head[:4] = b"RW\x03\x04"
    struct.pack_into("<I", head, 268, len(files))
    off = 272 + 32 * len(files)
    toc, data = bytearray(), bytearray()
    for ph, chunk in files.items():
        usz = len(decompress(chunk))
        toc += struct.pack("<QIIIBBHQ", ph, off, len(chunk), usz, 3, 0, 0, xx3(chunk))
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


if __name__ == "__main__":
    unittest.main()
