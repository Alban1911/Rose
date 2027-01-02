"""The shadow overlay: patches go into copies and DATA/FINAL is a junction.

Every WAD and folder here is a small stand-in built in a temporary folder:
the tests never open a real game file.
"""
import ctypes
import json
import os
import tempfile
import threading
import unittest
from ctypes import wintypes
from pathlib import Path
from unittest.mock import MagicMock, patch

from injection.tests.test_wadalign_patch import _Watched, make_wad, patch_for
from injection.wadalign import shadow as shadow_module
from injection.wadalign.build import Patch
from injection.wadalign.patch import PatchError, PatchStore
from injection.wadalign.shadow import ShadowError, ShadowOverlay

_KERNEL32 = None


def _kernel32():
    global _KERNEL32
    if _KERNEL32 is None:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.HANDLE]
        k.CreateFileW.restype = wintypes.HANDLE
        k.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                               ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        k.ReadFile.restype = wintypes.BOOL
        k.SetFilePointer.argtypes = [wintypes.HANDLE, wintypes.LONG, ctypes.c_void_p,
                                     wintypes.DWORD]
        k.SetFilePointer.restype = wintypes.DWORD
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL
        _KERNEL32 = k
    return _KERNEL32


def open_read_only(path: str):
    """A handle like the game's: read access, share read only (no delete)."""
    kernel32 = _kernel32()
    handle = kernel32.CreateFileW(path, 0x80000000, 1, None, 3, 0, None)
    if handle in (0, None, wintypes.HANDLE(-1).value):
        raise OSError(f"cannot open {path}: Windows error {ctypes.get_last_error()}")
    return kernel32, handle


def read_handle(kernel32, handle, size=8192):
    buf = ctypes.create_string_buffer(size)
    n = wintypes.DWORD()
    if not kernel32.ReadFile(handle, buf, size, ctypes.byref(n), None):
        raise OSError(f"ReadFile failed: Windows error {ctypes.get_last_error()}")
    return buf.raw[:n.value]


@unittest.skipUnless(os.name == "nt", "junctions and shadow overlays are Windows-only")
class ShadowOverlayTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "state"
        self.final = self.root / "Game" / "DATA" / "FINAL"
        self.final.mkdir(parents=True)
        self.host = self.final / "Global.wad.client"
        self.champ = self.final / "Champions" / "Annie.wad.client"
        self.champ.parent.mkdir()
        self.map = self.final / "Maps" / "Shipping" / "Map11.wad.client"
        self.map.parent.mkdir(parents=True)
        self.host_slots = make_wad(self.host, [b"A" * 64, b"B" * 64])
        self.champ_slots = make_wad(self.champ, [b"C" * 32])
        make_wad(self.map, [b"M" * 48])
        self.host_orig = self.host.read_bytes()
        self.champ_orig = self.champ.read_bytes()
        self.map_orig = self.map.read_bytes()
        self.shadow = ShadowOverlay(self.state, self.final)
        self.store = PatchStore(self.state, shadow=self.shadow)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        # Put DATA/FINAL back before the temporary folder is removed
        try:
            if self.shadow.has_marker() or shadow_module._is_junction(self.final):
                self.shadow.detach()
        except Exception:
            pass

    def patch(self, host_new=b"b" * 64, champ_new=b"c" * 32):
        return Patch(wads=[
            patch_for(self.host, [(self.host_slots[1], host_new)]),
            patch_for(self.champ, [(self.champ_slots[0], champ_new)]),
        ], skins=["1001.fantome"], final_dir=str(self.final))

    def test_apply_writes_only_the_shadow_copies(self):
        self.store.apply(self.patch())

        self.assertTrue(self.store.applied())
        self.assertTrue(self.shadow.active())
        self.assertTrue(shadow_module._is_junction(self.final))
        # The game's folder, renamed aside, still holds its own bytes
        clean = self.shadow.clean_dir
        self.assertTrue(clean.is_dir())
        self.assertEqual((clean / "Global.wad.client").read_bytes(), self.host_orig)
        self.assertEqual((clean / "Champions" / "Annie.wad.client").read_bytes(), self.champ_orig)
        self.assertEqual((clean / "Maps" / "Shipping" / "Map11.wad.client").read_bytes(), self.map_orig)
        # The copies are patched, and so is what the game opens through DATA/FINAL
        self.assertIn(b"b" * 64, self.shadow.copy_path(str(self.host)).read_bytes())
        self.assertIn(b"c" * 32, self.shadow.copy_path(str(self.champ)).read_bytes())
        self.assertIn(b"b" * 64, self.host.read_bytes())
        self.assertIn(b"c" * 32, self.champ.read_bytes())
        self.assertEqual(self.map.read_bytes(), self.map_orig)
        # An unmodified WAD is in the tree, not copied
        self.assertFalse(self.shadow.copy_path(str(self.map)).exists())
        self.assertTrue((self.shadow.tree_dir / "Maps" / "Shipping" / "Map11.wad.client").is_file())
        # The record names the shadow copy
        state = json.loads((self.state / "applied.json").read_text(encoding="utf-8"))
        self.assertTrue(all(w.get("shadow") for w in state["wads"]))

    def test_detach_puts_the_games_own_folder_back(self):
        self.store.apply(self.patch())
        kernel32, handle = open_read_only(str(self.host))
        try:
            self.assertIn(b"b" * 64, read_handle(kernel32, handle))
            self.assertTrue(self.shadow.detach())
            self.assertFalse(self.shadow.active())
            self.assertFalse(shadow_module._is_junction(self.final))
            self.assertEqual(self.host.read_bytes(), self.host_orig)
            self.assertEqual(self.champ.read_bytes(), self.champ_orig)
            self.assertEqual(self.map.read_bytes(), self.map_orig)
            # The copy still holds the patch until the game exits
            self.assertIn(b"b" * 64, self.shadow.copy_path(str(self.host)).read_bytes())
            # The open handle still reads the shadow file
            kernel32.SetFilePointer(handle, 0, None, 0)
            self.assertIn(b"b" * 64, read_handle(kernel32, handle))
            # While the game holds the copy, it cannot be restored yet
            self.assertFalse(self.store.restore(lock_timeout=0))
            self.assertTrue(self.store.applied())
        finally:
            kernel32.CloseHandle(handle)
        self.assertTrue(self.store.restore())
        self.assertFalse(self.store.applied())
        self.assertEqual(self.shadow.copy_path(str(self.host)).read_bytes(), self.host_orig)
        self.assertEqual(self.shadow.copy_path(str(self.champ)).read_bytes(), self.champ_orig)
        self.assertFalse(self.shadow.has_marker())
        self.assertFalse(self.shadow.tree_dir.exists())

    def test_a_cached_clean_copy_is_reused_and_a_updated_wad_is_copied_again(self):
        self.store.apply(self.patch())
        self.assertTrue(self.store.restore())
        copy = self.shadow.copy_path(str(self.host))
        with patch.object(self.shadow, "_copy_now", wraps=self.shadow._copy_now) as copy_now:
            self.store.apply(self.patch(b"d" * 64))
            copy_now.assert_not_called()
        self.assertIn(b"d" * 64, copy.read_bytes())
        self.assertTrue(self.store.restore())

        # A game update changes the WAD: its cached copy is no longer the game's
        new_slots = make_wad(self.host, [b"A" * 64, b"E" * 64])
        new_host = patch_for(self.host, [(new_slots[1], b"e" * 64)])
        updated = Patch(wads=[new_host], skins=["x"], final_dir=str(self.final))
        with patch.object(self.shadow, "_copy_now", wraps=self.shadow._copy_now) as copy_now:
            self.store.apply(updated)
            self.assertEqual(copy_now.call_count, 1)
        self.assertIn(b"e" * 64, self.shadow.copy_path(str(self.host)).read_bytes())
        self.assertTrue(self.store.restore())

    def test_a_cached_copy_does_not_hide_a_game_update(self):
        p = self.patch()
        self.store.apply(p)
        self.assertTrue(self.store.restore())
        # The game updates the WAD after the copy was cached
        make_wad(self.host, [b"A" * 64, b"B" * 64, b"new file"])
        updated_orig = self.host.read_bytes()
        with self.assertRaises(PatchError):
            self.store.apply(p)
        self.assertFalse(self.shadow.active())
        self.assertFalse(shadow_module._is_junction(self.final))
        self.assertEqual(self.host.read_bytes(), updated_orig)
        self.assertFalse(self.store.applied())

    def test_prefetch_copies_ahead_and_apply_does_not_copy_it_again(self):
        p = self.patch()
        self.shadow.prefetch(p.wads)
        with self.shadow._copy_lock:
            threads = [entry[0] for entry in self.shadow._prefetch.values()]
        for thread in threads:
            thread.join(10)
            self.assertFalse(thread.is_alive())
        with patch.object(self.shadow, "_copy_now", wraps=self.shadow._copy_now) as copy_now:
            self.store.apply(p)
            copy_now.assert_not_called()
        self.assertTrue(self.shadow.active())
        self.assertTrue(self.store.restore())

    def test_prefetch_paths_copies_host_wads_before_a_patch_is_built(self):
        self.shadow.prefetch_paths([self.host, self.map, self.champ])
        with self.shadow._copy_lock:
            threads = [entry[0] for entry in self.shadow._prefetch.values()]
        for thread in threads:
            thread.join(10)
            self.assertFalse(thread.is_alive())
        self.assertEqual(self.shadow.copy_path(str(self.host)).read_bytes(), self.host_orig)
        self.assertEqual(self.shadow.copy_path(str(self.map)).read_bytes(), self.map_orig)
        self.assertEqual(self.shadow.copy_path(str(self.champ)).read_bytes(), self.champ_orig)
        # The patch built later finds the copies already clean and does not copy them again
        with patch.object(self.shadow, "_copy_now", wraps=self.shadow._copy_now) as copy_now:
            self.store.apply(self.patch())
            copy_now.assert_not_called()
        self.assertTrue(self.shadow.active())
        self.assertTrue(self.store.restore())

    def test_a_cancelled_prepare_writes_nothing(self):
        with self.assertRaises(ShadowError):
            self.shadow.prepare(self.patch(), cancelled=lambda: True)
        self.assertFalse(self.shadow.copy_path(str(self.host)).exists())
        self.assertEqual(self.host.read_bytes(), self.host_orig)
        self.assertFalse(self.store.applied())

    def test_an_activation_failure_takes_the_patch_out_and_keeps_final_clean(self):
        with patch.object(shadow_module, "_create_junction",
                          side_effect=ShadowError("no junction for you")):
            with self.assertRaises(PatchError):
                self.store.apply(self.patch())
        self.assertFalse(self.shadow.active())
        self.assertFalse(shadow_module._is_junction(self.final))
        self.assertEqual(self.host.read_bytes(), self.host_orig)
        self.assertEqual(self.champ.read_bytes(), self.champ_orig)
        self.assertFalse(self.store.applied())
        self.assertEqual(self.shadow.copy_path(str(self.host)).read_bytes(), self.host_orig)
        self.assertFalse(self.shadow.has_marker())
        self.assertFalse(self.shadow.tree_dir.exists())

    def test_a_write_failure_takes_the_patch_out_without_touching_the_game_folder(self):
        def failing(name):
            if name == "Annie.wad.client":
                raise OSError(5, "the disk gave up")

        import injection.wadalign.patch as patch_module

        real = patch_module._open_rw

        def open_rw(path, *args):
            f = real(path, *args)
            if Path(path).name == "Annie.wad.client":
                return _Watched(f, Path(path).name, failing)
            return f

        with patch.object(patch_module, "_open_rw", side_effect=open_rw):
            with self.assertRaises(PatchError):
                self.store.apply(self.patch())
        self.assertFalse(self.shadow.active())
        self.assertFalse(shadow_module._is_junction(self.final))
        self.assertEqual(self.host.read_bytes(), self.host_orig)
        self.assertEqual(self.champ.read_bytes(), self.champ_orig)
        self.assertFalse(self.store.applied())
        self.assertEqual(self.shadow.copy_path(str(self.host)).read_bytes(), self.host_orig)

    def test_recovery_puts_final_back_and_the_next_start_restores_the_copies(self):
        self.store.apply(self.patch())
        # A new Rose starts after the old one was killed: only disk state is left
        overlay = ShadowOverlay.recover(self.state)
        self.assertIsNotNone(overlay)
        self.assertFalse(overlay.active())
        self.assertFalse(shadow_module._is_junction(self.final))
        self.assertEqual(self.host.read_bytes(), self.host_orig)
        self.assertEqual(self.champ.read_bytes(), self.champ_orig)
        self.assertIn(b"b" * 64, overlay.copy_path(str(self.host)).read_bytes())

        again = PatchStore(self.state, shadow=overlay)
        self.assertTrue(again.applied())
        self.assertTrue(again.restore())
        self.assertEqual(overlay.copy_path(str(self.host)).read_bytes(), self.host_orig)
        self.assertEqual(overlay.copy_path(str(self.champ)).read_bytes(), self.champ_orig)
        self.assertFalse(overlay.has_marker())

    def test_a_crash_left_without_a_marker_recovers_nothing(self):
        self.assertIsNone(ShadowOverlay.recover(self.state))


@unittest.skipUnless(os.name == "nt", "junctions and shadow overlays are Windows-only")
class ShadowLoadedDetachTests(unittest.TestCase):
    """The backend puts DATA/FINAL back after the loading screen, while the
    game runs, and leaves the copies for the exit restore."""

    def test_restore_loaded_game_detaches_instead_of_restoring_copies(self):
        from injection.core import backend as backend_module
        from injection.core.backend import WadAlignBackend

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        game = root / "Game"
        (game / "DATA" / "FINAL").mkdir(parents=True)
        p = patch.object(backend_module, "state_dir", return_value=root / "state")
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(WadAlignBackend, "_warm_up")
        p.start()
        self.addCleanup(p.stop)
        backend = WadAlignBackend(game, lambda: 11)
        backend.store = MagicMock()
        backend.store.applied.return_value = True
        backend.store.restore.return_value = True
        # A marker says an overlay is active
        backend.shadow.marker.parent.mkdir(parents=True, exist_ok=True)
        backend.shadow.marker.write_text(json.dumps({
            "version": 1, "final_dir": str(backend.final_dir),
            "clean_dir": str(backend.final_dir.with_name("FINAL.rose_clean")),
            "tree_dir": str(backend.shadow.tree_dir), "detached": False,
        }), encoding="utf-8")

        with patch.object(backend.shadow, "detach", return_value=True) as detach_mock:
            self.assertTrue(backend.restore_loaded_game())
        detach_mock.assert_called_once()
        backend.store.restore.assert_not_called()

    def test_a_detach_that_cannot_be_done_yet_is_retried_while_the_game_runs(self):
        from injection.core import backend as backend_module
        from injection.core.backend import WadAlignBackend

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        game = root / "Game"
        (game / "DATA" / "FINAL").mkdir(parents=True)
        p = patch.object(backend_module, "state_dir", return_value=root / "state")
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(WadAlignBackend, "_warm_up")
        p.start()
        self.addCleanup(p.stop)
        backend = WadAlignBackend(game, lambda: 11)
        backend.store = MagicMock()
        backend.store.applied.return_value = True
        backend.shadow.marker.parent.mkdir(parents=True, exist_ok=True)
        backend.shadow.marker.write_text(json.dumps({
            "version": 1, "final_dir": str(backend.final_dir),
            "clean_dir": str(backend.final_dir.with_name("FINAL.rose_clean")),
            "tree_dir": str(backend.shadow.tree_dir), "detached": False,
        }), encoding="utf-8")
        done = threading.Event()
        calls = []

        def detach():
            calls.append(1)
            if len(calls) == 1:
                return False  # the junction could not be removed yet
            done.set()
            return True

        with patch.object(backend.shadow, "detach", side_effect=detach), \
                patch.object(backend.shadow, "has_marker", return_value=True), \
                patch.object(backend_module, "LOADED_RESTORE_RETRY_S", 0.01):
            self.assertFalse(backend.restore_loaded_game())
            watch = backend._loaded_watch
            self.assertTrue(done.wait(5))
            watch.join(5)
        self.assertFalse(watch.is_alive())
        self.assertEqual(len(calls), 2)
        backend.store.restore.assert_not_called()

    def test_a_delayed_detach_waits_for_the_loading_screen(self):
        from injection.core import backend as backend_module
        from injection.core.backend import WadAlignBackend

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        game = root / "Game"
        (game / "DATA" / "FINAL").mkdir(parents=True)
        p = patch.object(backend_module, "state_dir", return_value=root / "state")
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(WadAlignBackend, "_warm_up")
        p.start()
        self.addCleanup(p.stop)
        backend = WadAlignBackend(game, lambda: 11)
        backend.store = MagicMock()
        backend.store.applied.return_value = True
        backend.shadow.marker.parent.mkdir(parents=True, exist_ok=True)
        backend.shadow.marker.write_text(json.dumps({
            "version": 1, "final_dir": str(backend.final_dir),
            "clean_dir": str(backend.final_dir.with_name("FINAL.rose_clean")),
            "tree_dir": str(backend.shadow.tree_dir), "detached": False,
        }), encoding="utf-8")
        done = threading.Event()

        def detach():
            done.set()
            return True

        with patch.object(backend.shadow, "detach", side_effect=detach) as detach_mock, \
                patch.object(backend_module, "LOADED_RESTORE_RETRY_S", 0.01):
            self.assertFalse(backend.restore_loaded_game(delay=0.05))
            watch = backend._loaded_watch
            detach_mock.assert_not_called()
            self.assertTrue(done.wait(5))
            watch.join(5)
        self.assertFalse(watch.is_alive())
        backend.store.restore.assert_not_called()


if __name__ == "__main__":
    unittest.main()
