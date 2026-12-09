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
from injection.wadalign.wad import content_digest, read_head_and_toc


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
        wp.slots.append(SlotPatch(off, csz, new, content_digest(data[off:off + csz]), content_digest(new),
                                  data[off:off + csz]))
    return wp


class _Watched:
    """A game file opened for writing, whose writes are told to *on_write*
    (which can fail them)."""

    def __init__(self, f, name, on_write):
        self._f, self._name, self._on_write = f, name, on_write

    def write(self, data):
        self._on_write(self._name)
        return self._f.write(data)

    def __getattr__(self, attr):
        return getattr(self._f, attr)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._f.close()


def watching_writes(on_write):
    """Every write to a game file goes through *on_write*(the WAD's name) first."""
    real_open = patch_module._open_rw

    def opening(path, *args):
        return _Watched(real_open(path, *args), Path(path).name, on_write)

    return patch.object(patch_module, "_open_rw", side_effect=opening)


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
        with watching_writes(lambda name: seen.append((name, self.store.applied()))):
            self.store.apply(self.patch)
        self.assertEqual(seen, [("Global.wad.client", True), ("Annie.wad.client", True)])

    def test_hosts_are_written_first_and_restored_last(self):
        order = []
        with watching_writes(order.append):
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

    def test_a_wad_in_use_stops_the_patch_before_anything_is_written(self):
        real_open = patch_module._open_rw
        written = []

        def failing(path, *args):
            if Path(path).name == "Annie.wad.client":
                raise WadLocked("Annie.wad.client is in use by another program")
            return _Watched(real_open(path, *args), Path(path).name, written.append)

        with patch.object(patch_module, "_open_rw", side_effect=failing), \
                patch.object(patch_module, "_write_durably") as recorded:
            with self.assertRaises(WadLocked):
                self.store.apply(self.patch, lock_timeout=0)
        self.assertEqual(written, [])  # not even the host, opened before it
        recorded.assert_not_called()
        self.assertEqual(self.host.read_bytes(), self.host_orig)
        self.assertFalse(self.store.applied())

    def test_a_write_that_fails_halfway_is_taken_back_out(self):
        def failing(name):
            if name == "Annie.wad.client":
                raise OSError(5, "the disk gave up")

        with watching_writes(failing):
            with self.assertRaises(PatchError):
                self.store.apply(self.patch)
        self.assertEqual(self.host.read_bytes(), self.host_orig)
        self.assertEqual(self.champ.read_bytes(), self.champ_orig)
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
        def dies(name):
            if name == "Annie.wad.client":
                raise SystemExit("Rose killed")

        # The rollback dies with Rose too: only the record on disk is left
        with watching_writes(dies), \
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


class OriginalsKeptAheadTests(unittest.TestCase):
    """A patch built ahead has the game's own bytes kept before the threshold:
    applying it copies nothing, and restore still puts everything back."""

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
        self.originals = (self.host.read_bytes(), self.champ.read_bytes())

    def patch(self):
        return Patch(wads=[
            patch_for(self.host, [(self.host_slots[1], b"b" * 64)]),
            patch_for(self.champ, [(self.champ_slots[0], b"c" * 32)]),
        ], skins=["1001.fantome"], final_dir=str(self.root))

    def record(self):
        return json.loads((self.root / "state" / "applied.json").read_text(encoding="utf-8"))

    def test_the_threshold_copies_nothing_and_restore_reads_what_was_kept(self):
        patch_ = self.patch()
        self.store.keep_originals(patch_)
        self.assertTrue(all(s.orig is None for w in patch_.wads for s in w.slots))  # let go of

        self.store.apply(patch_)

        self.assertEqual((self.root / "state" / "applied.bin").read_bytes(), b"")
        self.assertTrue(all(s.get("packed") for w in self.record()["wads"] for s in w["slots"]))
        self.assertIn(b"c" * 32, self.champ.read_bytes())
        # Another Rose, started after a crash, finds what it needs on disk
        self.assertTrue(PatchStore(self.root / "state").restore())
        self.assertEqual((self.host.read_bytes(), self.champ.read_bytes()), self.originals)

    def test_a_slot_not_kept_ahead_is_saved_at_the_threshold(self):
        patch_ = self.patch()
        patch_.wads[1].slots[0].orig = None  # only the host's was kept
        self.store.keep_originals(patch_)

        self.store.apply(self.patch())

        self.assertEqual((self.root / "state" / "applied.bin").read_bytes(), b"C" * 32)
        self.assertTrue(self.store.restore())
        self.assertEqual((self.host.read_bytes(), self.champ.read_bytes()), self.originals)

    def test_the_same_slot_is_kept_once(self):
        self.store.keep_originals(self.patch())
        size = self.store.pack.size()
        self.store.keep_originals(self.patch())
        self.assertEqual(self.store.pack.size(), size)

    def test_kept_originals_that_are_gone_are_told_as_lost(self):
        self.store.keep_originals(self.patch())
        self.store.apply(self.patch())
        (self.root / "state" / "originals.pack").unlink()

        with self.assertRaises(PatchRecordLost):
            PatchStore(self.root / "state").restore()
        self.assertFalse(self.store.applied())

    def test_what_a_crash_left_half_written_is_not_an_entry(self):
        self.store.keep_originals(self.patch())
        pack = self.root / "state" / "originals.pack"
        whole = pack.read_bytes()
        pack.write_bytes(whole + b"RWO1" + b"\x11" * 16 + (500).to_bytes(8, "little") + b"half")

        again = PatchStore(self.root / "state")
        again.keep_originals(self.patch())  # the entries before it are still found
        again.apply(self.patch())
        self.assertEqual((self.root / "state" / "applied.bin").read_bytes(), b"")
        self.assertTrue(again.restore())
        self.assertEqual((self.host.read_bytes(), self.champ.read_bytes()), self.originals)

        # The next entry is written over it: the file reads back whole
        other = Patch(wads=[patch_for(self.host, [(self.host_slots[0], b"a" * 64)])], skins=["x"],
                      final_dir=str(self.root))
        digest = other.wads[0].slots[0].orig_digest
        again.keep_originals(other)
        self.assertEqual(pack.read_bytes()[:len(whole)], whole)
        self.assertEqual(pack.stat().st_size, len(whole) + 28 + 64)
        self.assertEqual(PatchStore(self.root / "state").pack.read(digest), b"A" * 64)

    def test_a_pack_another_store_started_over_is_read_again(self):
        """What a store remembers of the file never stands for the file."""
        self.store.keep_originals(self.patch())
        other = PatchStore(self.root / "state")
        other.pack.start_over()
        host_only = Patch(wads=[patch_for(self.host, [(self.host_slots[1], b"b" * 64)])], skins=["x"],
                          final_dir=str(self.root))
        other.keep_originals(host_only)  # the pack now holds the host's slot only

        self.store.apply(self.patch())

        self.assertEqual((self.root / "state" / "applied.bin").read_bytes(), b"B" * 64 + b"C" * 32)
        self.assertTrue(PatchStore(self.root / "state").restore())
        self.assertEqual((self.host.read_bytes(), self.champ.read_bytes()), self.originals)

    def test_restore_reads_the_pack_as_it_is_on_disk(self):
        self.store.keep_originals(self.patch())
        other = PatchStore(self.root / "state")
        other.pack.refresh()  # read before the patch's originals were all there
        more = Patch(wads=[patch_for(self.host, [(self.host_slots[0], b"a" * 64)])], skins=["x"],
                     final_dir=str(self.root))
        self.store.keep_originals(more)
        self.store.apply(more)

        self.assertTrue(other.restore())
        self.assertEqual(self.host.read_bytes(), self.originals[0])

    def test_originals_an_earlier_rose_kept_count_once_read_back(self):
        self.store.keep_originals(self.patch())
        size = self.store.pack.size()

        later = PatchStore(self.root / "state")
        later.apply(self.patch())  # nothing read them back yet: saved at the threshold
        self.assertEqual((self.root / "state" / "applied.bin").read_bytes(), b"B" * 64 + b"C" * 32)
        self.assertTrue(later.restore())

        later.keep_originals(self.patch())  # read back, not written again
        self.assertEqual(later.pack.size(), size)
        later.apply(self.patch())
        self.assertEqual((self.root / "state" / "applied.bin").read_bytes(), b"")
        self.assertTrue(later.restore())
        self.assertEqual((self.host.read_bytes(), self.champ.read_bytes()), self.originals)

    def test_kept_originals_damaged_since_are_written_again(self):
        self.store.keep_originals(self.patch())
        pack = self.root / "state" / "originals.pack"
        whole = bytearray(pack.read_bytes())
        whole[-1] ^= 0xFF  # the champion's slot, damaged on disk
        pack.write_bytes(bytes(whole))

        later = PatchStore(self.root / "state")
        later.keep_originals(self.patch())
        later.apply(self.patch())

        self.assertEqual((self.root / "state" / "applied.bin").read_bytes(), b"")
        self.assertTrue(PatchStore(self.root / "state").restore())
        self.assertEqual((self.host.read_bytes(), self.champ.read_bytes()), self.originals)

    def test_bytes_are_never_kept_under_a_digest_that_is_not_theirs(self):
        patch_ = self.patch()
        patch_.wads[1].slots[0].orig = b"X" * 32  # not what the digest names
        self.store.keep_originals(patch_)

        self.store.apply(self.patch())

        self.assertEqual((self.root / "state" / "applied.bin").read_bytes(), b"C" * 32)
        self.assertTrue(self.store.restore())
        self.assertEqual((self.host.read_bytes(), self.champ.read_bytes()), self.originals)

    def test_the_pack_is_not_started_over_under_an_applied_patch(self):
        again = self.patch()  # of the game's own bytes, as a build makes it
        self.store.keep_originals(self.patch())
        self.store.apply(self.patch())
        size = self.store.pack.size()

        with patch.object(patch_module, "PACK_LIMIT", 1):
            self.store.keep_originals(again)
        self.assertEqual(self.store.pack.size(), size)
        self.assertTrue(self.store.restore())
        self.assertEqual((self.host.read_bytes(), self.champ.read_bytes()), self.originals)

        with patch.object(patch_module, "PACK_LIMIT", 1):  # nothing applied: started over, kept again
            self.store.keep_originals(self.patch())
        self.assertEqual(self.store.pack.size(), size)

    def test_a_record_an_older_rose_wrote_is_still_restored(self):
        """Version 1: SHA-256 of each slot, every original in applied.bin"""
        self.store.apply(self.patch())
        state = self.record()
        originals = (self.root / "state" / "applied.bin").read_bytes()
        for w, game in zip(state["wads"], (self.host, self.champ)):
            data = game.read_bytes()
            for s in w["slots"]:
                orig = originals[s["orig_at"]:s["orig_at"] + s["csz"]]
                s["orig_sha256"], s["new_sha256"] = sha(orig), sha(data[s["off"]:s["off"] + s["csz"]])
                del s["orig_digest"], s["new_digest"]
        state["version"] = 1
        state["bin_sha256"] = sha(originals)
        del state["bin_digest"]
        (self.root / "state" / "applied.json").write_text(json.dumps(state), encoding="utf-8")

        self.assertTrue(PatchStore(self.root / "state").restore())
        self.assertEqual((self.host.read_bytes(), self.champ.read_bytes()), self.originals)


if __name__ == "__main__":
    unittest.main()
