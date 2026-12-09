"""Writing a patch into game WADs and taking it back out (injection.wadalign.patch).

Every WAD here is a small stand-in built in a temporary folder: the tests never
open a real game file.
"""
import hashlib
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from injection.wadalign import patch as patch_module
from injection.wadalign.build import Patch, SlotPatch, WadPatch
from injection.wadalign.patch import PatchError, PatchRecordLost, PatchStore, WadLocked
from injection.wadalign.wad import read_head_and_toc


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def make_wad(path: Path, chunks):
    """A WAD v3 stand-in holding *chunks* (bytes) one after another; their slots."""
    n = len(chunks)
    head = bytearray(272)
    head[:4] = b"RW\x03\x04"
    struct.pack_into("<I", head, 268, n)
    off = 272 + 32 * n
    toc = bytearray()
    slots = []
    for i, data in enumerate(chunks):
        toc += struct.pack("<QIIIBBHQ", 1000 + i, off, len(data), len(data), 3, 0, 0, 0)
        slots.append((off, len(data)))
        off += len(data)
    path.write_bytes(bytes(head) + bytes(toc) + b"".join(chunks))
    return slots


def patch_for(path: Path, changes):
    """A Patch putting each (slot, new bytes) of *changes* into the WAD at *path*."""
    head, toc = read_head_and_toc(str(path))
    data = path.read_bytes()
    wp = WadPatch(game=str(path), size=len(data), toc_sha256=sha(head + toc))
    for (off, csz), new in changes:
        wp.slots.append(SlotPatch(off, csz, new, sha(data[off:off + csz]), sha(new)))
    return wp


class PatchStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = PatchStore(self.root / "state")
        self.host = self.root / "Global.wad.client"
        self.champ = self.root / "Champions" / "Annie.wad.client"
        self.champ.parent.mkdir()
        self.host_slots = make_wad(self.host, [b"A" * 64, b"B" * 64])
        self.champ_slots = make_wad(self.champ, [b"C" * 32])
        self.host_orig = self.host.read_bytes()
        self.champ_orig = self.champ.read_bytes()
        self.patch = Patch(wads=[
            patch_for(self.host, [(self.host_slots[1], b"b" * 64)]),
            patch_for(self.champ, [(self.champ_slots[0], b"c" * 32)]),
        ], skins=["1001.fantome"], final_dir=str(self.root))

    def test_apply_writes_every_slot_and_restore_brings_the_game_back(self):
        self.store.apply(self.patch)

        self.assertTrue(self.store.applied())
        self.assertEqual(self.store.applied_skins(), ["1001.fantome"])
        self.assertIn(b"A" * 64 + b"b" * 64, self.host.read_bytes())
        self.assertIn(b"c" * 32, self.champ.read_bytes())

        self.assertTrue(self.store.restore())
        self.assertFalse(self.store.applied())
        self.assertEqual(self.host.read_bytes(), self.host_orig)
        self.assertEqual(self.champ.read_bytes(), self.champ_orig)

    def test_the_files_keep_their_times(self):
        os.utime(self.champ, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
        self.patch.wads[1] = patch_for(self.champ, [(self.champ_slots[0], b"c" * 32)])
        self.store.apply(self.patch)
        self.assertEqual(self.champ.stat().st_mtime_ns, 1_600_000_000_000_000_000)
        self.store.restore()
        self.assertEqual(self.champ.stat().st_mtime_ns, 1_600_000_000_000_000_000)

    def test_the_originals_are_saved_before_the_first_game_file_changes(self):
        seen = []
        real_open = patch_module._open_rw

        def opening(path, *args):
            seen.append((Path(path).name, self.store.applied()))
            return real_open(path, *args)

        with patch.object(patch_module, "_open_rw", side_effect=opening):
            self.store.apply(self.patch)
        self.assertEqual(seen, [("Global.wad.client", True), ("Annie.wad.client", True)])

    def test_hosts_are_written_first_and_restored_last(self):
        order = []
        real_open = patch_module._open_rw

        def opening(path, *args):
            order.append(Path(path).name)
            return real_open(path, *args)

        with patch.object(patch_module, "_open_rw", side_effect=opening):
            self.store.apply(self.patch)
            self.store.restore()
        self.assertEqual(order, ["Global.wad.client", "Annie.wad.client", "Annie.wad.client", "Global.wad.client"])

    def test_a_second_patch_waits_for_the_first_to_be_restored(self):
        self.store.apply(self.patch)
        with self.assertRaises(PatchError):
            self.store.apply(self.patch)

    def test_nothing_is_written_to_a_wad_of_another_version(self):
        self.host.write_bytes(self.host_orig + b"update")
        with self.assertRaises(PatchError):
            self.store.apply(self.patch)
        self.assertFalse(self.store.applied())
        self.assertEqual(self.champ.read_bytes(), self.champ_orig)

    def test_nothing_is_written_over_bytes_that_are_not_the_games(self):
        data = bytearray(self.champ_orig)
        off, csz = self.champ_slots[0]
        data[off:off + csz] = b"X" * csz
        self.champ.write_bytes(bytes(data))
        with self.assertRaises(PatchError):
            self.store.apply(self.patch)
        self.assertEqual(self.host.read_bytes(), self.host_orig)

    def test_a_damaged_patch_is_refused_before_anything_is_written(self):
        self.patch.wads[0].slots[0].data = b"z" * 64
        with self.assertRaises(PatchError):
            self.store.apply(self.patch)
        self.assertEqual(self.host.read_bytes(), self.host_orig)

    def test_a_write_that_fails_halfway_is_taken_back_out(self):
        real_open = patch_module._open_rw

        def failing(path, *args):
            if Path(path).name == "Annie.wad.client":
                raise WadLocked("Annie.wad.client is in use by another program")
            return real_open(path, *args)

        with patch.object(patch_module, "_open_rw", side_effect=failing):
            with self.assertRaises(WadLocked):
                self.store.apply(self.patch, lock_timeout=0)
        self.assertEqual(self.host.read_bytes(), self.host_orig)
        self.assertFalse(self.store.applied())

    def test_a_crash_leaves_what_the_next_start_restores(self):
        self.store.apply(self.patch)
        # A new Rose (the old one was killed): only the state on disk is left
        self.assertTrue(PatchStore(self.root / "state").restore())
        self.assertEqual(self.host.read_bytes(), self.host_orig)
        self.assertEqual(self.champ.read_bytes(), self.champ_orig)

    def test_a_slot_left_half_written_gets_its_original_bytes_back(self):
        self.store.apply(self.patch)
        data = bytearray(self.champ.read_bytes())
        off, _ = self.champ_slots[0]
        data[off:off + 16] = b"C" * 16  # half the old bytes, half the new
        self.champ.write_bytes(bytes(data))
        self.assertTrue(self.store.restore())
        self.assertEqual(self.champ.read_bytes(), self.champ_orig)

    def test_a_wad_the_game_updated_is_left_alone(self):
        self.store.apply(self.patch)
        make_wad(self.host, [b"A" * 64, b"B" * 64, b"new file"])
        updated = self.host.read_bytes()
        self.assertTrue(self.store.restore())
        self.assertEqual(self.host.read_bytes(), updated)
        self.assertEqual(self.champ.read_bytes(), self.champ_orig)
        self.assertFalse(self.store.applied())

    def test_a_wad_that_is_gone_needs_no_restore(self):
        self.store.apply(self.patch)
        self.champ.unlink()
        self.assertTrue(self.store.restore())
        self.assertEqual(self.host.read_bytes(), self.host_orig)

    def test_a_locked_wad_is_kept_for_a_later_restore(self):
        self.store.apply(self.patch)
        real_open = patch_module._open_rw

        def locked(path, *args):
            if Path(path).name == "Global.wad.client":
                raise WadLocked("Global.wad.client is in use by another program")
            return real_open(path, *args)

        with patch.object(patch_module, "_open_rw", side_effect=locked):
            self.assertFalse(self.store.restore(lock_timeout=0))
        self.assertTrue(self.store.applied())
        self.assertEqual(self.champ.read_bytes(), self.champ_orig)
        state = json.loads((self.root / "state" / "applied.json").read_text())
        self.assertEqual([Path(w["game"]).name for w in state["wads"]], ["Global.wad.client"])

        self.assertTrue(self.store.restore())
        self.assertEqual(self.host.read_bytes(), self.host_orig)
        self.assertFalse(self.store.applied())

    def test_damaged_originals_are_never_written(self):
        self.store.apply(self.patch)
        (self.root / "state" / "applied.bin").write_bytes(b"\x00" * 96)
        with self.assertRaises(PatchError):
            self.store.restore()
        self.assertIn(b"b" * 64, self.host.read_bytes())
        self.assertFalse(self.store.applied())

    def test_an_unreadable_record_is_dropped_and_said(self):
        (self.root / "state").mkdir()
        (self.root / "state" / "applied.json").write_text("{")
        (self.root / "state" / "applied.bin").write_bytes(b"")
        with self.assertRaises(PatchRecordLost):
            self.store.restore()
        self.assertFalse(self.store.applied())

    def test_lost_originals_are_said(self):
        self.store.apply(self.patch)
        (self.root / "state" / "applied.bin").unlink()
        with self.assertRaises(PatchRecordLost):
            self.store.restore()
        self.assertFalse(self.store.applied())

    def test_a_record_that_cannot_be_read_right_now_is_kept(self):
        self.store.apply(self.patch)
        real = Path.read_bytes

        def scanned(path):
            if path.name == "applied.bin":
                raise PermissionError(13, "in use by an antivirus")
            return real(path)

        with patch.object(Path, "read_bytes", scanned):
            self.assertFalse(self.store.restore())
        self.assertTrue(self.store.applied())
        self.assertTrue(self.store.restore())
        self.assertEqual(self.host.read_bytes(), self.host_orig)

    def test_a_champion_that_cannot_be_restored_keeps_its_hosts_patched(self):
        self.store.apply(self.patch)
        real_open = patch_module._open_rw

        def locked(path, *args):
            if Path(path).name == "Annie.wad.client":
                raise WadLocked("Annie.wad.client is in use by another program")
            return real_open(path, *args)

        with patch.object(patch_module, "_open_rw", side_effect=locked):
            self.assertFalse(self.store.restore(lock_timeout=0))
        # Annie's skin0.bin still links to Global's slots: they stay as the patch made them
        self.assertIn(b"b" * 64, self.host.read_bytes())
        state = json.loads((self.root / "state" / "applied.json").read_text())
        self.assertEqual([Path(w["game"]).name for w in state["wads"]], ["Global.wad.client", "Annie.wad.client"])

        self.assertTrue(self.store.restore())
        self.assertEqual(self.host.read_bytes(), self.host_orig)
        self.assertEqual(self.champ.read_bytes(), self.champ_orig)

    def test_a_folder_that_is_gone_is_kept_for_later(self):
        self.store.apply(self.patch)
        away = self.root / "Champions.away"
        self.champ.parent.rename(away)  # a drive not mounted
        self.assertFalse(self.store.restore())
        self.assertTrue(self.store.applied())
        self.assertIn(b"b" * 64, self.host.read_bytes())  # stopped before the hosts

        away.rename(self.champ.parent)
        self.assertTrue(self.store.restore())
        self.assertEqual(self.champ.read_bytes(), self.champ_orig)
        self.assertEqual(self.host.read_bytes(), self.host_orig)

    def test_a_game_that_moved_is_restored_where_it_is_now(self):
        self.store.apply(self.patch)
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        moved = Path(other.name)
        for name in ("Global.wad.client", "Champions"):
            (self.root / name).rename(moved / name)
        self.assertTrue(self.store.restore(final_dir=moved))
        self.assertEqual((moved / "Global.wad.client").read_bytes(), self.host_orig)
        self.assertEqual((moved / "Champions" / "Annie.wad.client").read_bytes(), self.champ_orig)

    def test_a_crash_in_the_middle_of_writing_is_restored_at_the_next_start(self):
        real_open = patch_module._open_rw

        def dies(path, *args):
            if Path(path).name == "Annie.wad.client":
                raise SystemExit("Rose killed")
            return real_open(path, *args)

        # The rollback dies with Rose too: only the record on disk is left
        with patch.object(patch_module, "_open_rw", side_effect=dies), \
                patch.object(PatchStore, "restore", side_effect=SystemExit("Rose killed")):
            with self.assertRaises(SystemExit):
                self.store.apply(self.patch)
        self.assertIn(b"b" * 64, self.host.read_bytes())

        self.assertTrue(PatchStore(self.root / "state").restore())
        self.assertEqual(self.host.read_bytes(), self.host_orig)
        self.assertEqual(self.champ.read_bytes(), self.champ_orig)

    def test_the_game_starting_mid_apply_takes_the_patch_back_out(self):
        asked = []

        def cancelled():
            asked.append(True)
            return len(asked) > 1  # the game appears after the first WAD

        with self.assertRaises(PatchError):
            self.store.apply(self.patch, cancelled=cancelled)
        self.assertEqual(self.host.read_bytes(), self.host_orig)
        self.assertEqual(self.champ.read_bytes(), self.champ_orig)
        self.assertFalse(self.store.applied())

    def test_times_that_cannot_be_kept_do_not_keep_a_restored_wad(self):
        self.store.apply(self.patch)
        with patch.object(patch_module.os, "utime", side_effect=PermissionError(13, "denied")):
            self.assertTrue(self.store.restore())
        self.assertEqual(self.champ.read_bytes(), self.champ_orig)

    def test_a_broken_record_row_is_kept_for_later(self):
        self.store.apply(self.patch)
        path = self.root / "state" / "applied.json"
        state = json.loads(path.read_text())
        del state["wads"][1]["size"]
        path.write_text(json.dumps(state))
        self.assertFalse(self.store.restore())
        self.assertTrue(self.store.applied())

    def test_restoring_with_nothing_applied_does_nothing(self):
        self.assertTrue(self.store.restore())


class LockedOpenTests(unittest.TestCase):
    def test_a_held_file_is_retried_then_reported(self):
        with patch("builtins.open", side_effect=PermissionError(13, "in use")), \
                patch.object(patch_module.time, "sleep") as sleep:
            with self.assertRaises(WadLocked):
                patch_module._open_rw("Annie.wad.client", 0.0, None)
        sleep.assert_not_called()

    def test_a_cancelled_wait_stops_at_once(self):
        with patch("builtins.open", side_effect=PermissionError(13, "in use")):
            with self.assertRaises(WadLocked):
                patch_module._open_rw("Annie.wad.client", 60.0, lambda: True)


if __name__ == "__main__":
    unittest.main()
