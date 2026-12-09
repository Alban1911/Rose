"""The injection backend's choices: what it applies, when it refuses, when it restores.

The game's files and processes are stand-ins: nothing here touches League.
"""
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from injection.core import backend as backend_module
from injection.core.backend import WadAlignBackend, _packages
from injection.wadalign.build import GameFilesPatched
from injection.wadalign.patch import PatchRecordLost


def placed(skins=("1001",)):
    """A PatchBuilder stand-in that placed *skins*."""
    builder = MagicMock(skins=list(skins))
    builder.patch.return_value = MagicMock(size=96, wads=[MagicMock()], skins=list(skins), prepared=False)
    return builder


class BackendCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for target, kwargs in ((backend_module, {"attribute": "state_dir", "return_value": self.root / "state"}),
                               (WadAlignBackend, {"attribute": "_warm_up"}),
                               (backend_module, {"attribute": "report_issue"})):
            p = patch.object(target, **kwargs)
            mock = p.start()
            self.addCleanup(p.stop)
            if kwargs["attribute"] == "report_issue":
                self.reported = mock
        self.mods = self.root / "mods"
        self.mods.mkdir()
        with zipfile.ZipFile(self.mods / "1001", "w") as z:
            z.writestr("WAD/Annie.wad.client", b"RW")
        (self.mods / "a folder mod").mkdir()
        self.backend = WadAlignBackend(self.root / "Game", lambda: 11)
        self.backend.store = MagicMock()
        self.backend.store.applied.return_value = False
        self.backend.store.restore.return_value = True

    def game_running(self, pids):
        """The game's PIDs: a list, or a list per call (side effect), or None (no process list)."""
        kwargs = {"side_effect": pids} if callable(pids) else {"return_value": pids}
        p = patch.object(backend_module, "_game_pids", **kwargs)
        p.start()
        self.addCleanup(p.stop)

    def builder(self, *builders):
        p = patch.object(backend_module, "PatchBuilder", side_effect=list(builders) if len(builders) > 1 else None)
        mock = p.start()
        self.addCleanup(p.stop)
        if len(builders) == 1:
            mock.return_value = builders[0]
        return mock

    def codes(self):
        return [c.args[0] for c in self.reported.call_args_list]


class SkinPackageTests(BackendCase):
    def test_only_archives_are_applied(self):
        self.assertEqual(_packages(self.mods, ["1001", "a folder mod", "gone"]), [self.mods / "1001"])


class ApplyTests(BackendCase):
    def test_a_skin_is_built_and_written(self):
        self.game_running([])
        builder = self.builder(placed())
        self.assertTrue(self.backend.apply_mods(self.mods, ["1001"]))
        self.assertEqual(builder.call_args.args[1], 11)  # the game's map
        self.assertIsNone(builder.call_args.kwargs["cache_dir"])
        self.backend.store.apply.assert_called_once()
        self.assertIsNotNone(self.backend.last_injection_timing)

    def test_nothing_is_written_once_the_game_runs(self):
        self.game_running([4242])
        builder = self.builder(placed())
        self.assertFalse(self.backend.apply_mods(self.mods, ["1001"]))
        builder.assert_not_called()
        self.backend.store.apply.assert_not_called()
        self.assertEqual(self.codes(), ["INJECTION_GAME_RUNNING"])

    def test_nothing_is_written_without_a_process_list(self):
        self.game_running(None)
        self.assertFalse(self.backend.apply_mods(self.mods, ["1001"]))
        self.backend.store.apply.assert_not_called()

    def test_nothing_is_written_when_the_game_starts_during_the_build(self):
        pids = iter([[], [4242]])
        self.game_running(lambda: next(pids, [4242]))
        self.builder(placed())
        self.assertFalse(self.backend.apply_mods(self.mods, ["1001"]))
        self.backend.store.apply.assert_not_called()

    def test_the_write_is_cancelled_if_the_game_appears(self):
        pids = iter([[], [], [4242]])
        self.game_running(lambda: next(pids, [4242]))
        self.builder(placed())
        seen = []
        self.backend.store.apply.side_effect = lambda patch, **kw: seen.append(kw["cancelled"]())
        self.backend.apply_mods(self.mods, ["1001"])
        self.assertEqual(seen, [True])  # the cancel check the write runs sees the game

    def test_an_earlier_patch_is_taken_out_before_building(self):
        self.game_running([])
        calls = []
        self.backend.store.restore.side_effect = lambda **_: calls.append("restore") or True
        with patch.object(backend_module, "PatchBuilder",
                          side_effect=lambda *a, **k: calls.append("build") or placed()):
            self.assertTrue(self.backend.apply_mods(self.mods, ["1001"]))
        self.assertEqual(calls[:2], ["restore", "build"])

    def test_nothing_is_built_when_the_earlier_patch_stays(self):
        self.game_running([])
        self.backend.store.restore.return_value = False
        builder = self.builder(placed())
        self.assertFalse(self.backend.apply_mods(self.mods, ["1001"]))
        builder.assert_not_called()

    def test_a_lost_record_still_builds_which_checks_the_game_files(self):
        self.game_running([])
        self.backend.store.restore.side_effect = PatchRecordLost("gone")
        self.builder(placed())
        self.assertTrue(self.backend.apply_mods(self.mods, ["1001"]))

    def test_game_files_still_patched_ask_for_a_repair(self):
        self.game_running([])
        builder = placed()
        builder.patch.side_effect = GameFilesPatched("Annie.wad.client still holds a patch")
        self.builder(builder)
        self.assertFalse(self.backend.apply_mods(self.mods, ["1001"]))
        self.backend.store.apply.assert_not_called()
        self.assertEqual(self.codes(), ["GAME_FILES_NEED_REPAIR"])

    def test_any_error_fails_the_injection_not_rose(self):
        self.game_running([])
        for where in ("restore", "build", "apply"):
            with self.subTest(where=where):
                self.backend.store.restore.side_effect = RuntimeError("boom") if where == "restore" else None
                self.backend.store.apply.side_effect = RuntimeError("boom") if where == "apply" else None
                builder = placed()
                if where == "build":
                    builder.patch.side_effect = RuntimeError("boom")
                with patch.object(backend_module, "PatchBuilder", return_value=builder):
                    self.assertFalse(self.backend.apply_mods(self.mods, ["1001"]))

    def test_no_skin_placed_means_nothing_written(self):
        self.game_running([])
        self.builder(placed(()))
        self.assertFalse(self.backend.apply_mods(self.mods, ["1001"]))
        self.backend.store.apply.assert_not_called()

    def test_nothing_is_applied_once_rose_closes(self):
        self.game_running([])
        self.backend.shutdown()
        builder = self.builder(placed())
        self.assertFalse(self.backend.apply_mods(self.mods, ["1001"]))
        builder.assert_not_called()


class RestoreTests(BackendCase):
    def test_restore_is_immediate_without_a_game(self):
        self.game_running([])
        self.backend.store.applied.return_value = True
        self.backend.restore()
        self.backend.store.restore.assert_called_once()
        self.assertEqual(self.backend.store.restore.call_args.kwargs["final_dir"], self.root / "Game" / "DATA" / "FINAL")

    def test_restore_waits_for_the_game_to_exit_and_a_reconnect(self):
        self.backend.store.applied.return_value = True
        pids = iter([[4242], [4242], []])
        waited = []
        self.game_running(lambda: next(pids))
        with patch.object(backend_module, "_wait_for_exit", side_effect=lambda p: waited.append(p) or True):
            self.backend.restore()
            self.backend._exit_watch.join(5)
        self.assertEqual(waited, [[4242], [4242]])  # still running after the first wait: waited again
        self.backend.store.restore.assert_called_once()

    def test_a_game_that_cannot_be_waited_for_is_not_spun_on(self):
        self.backend.store.applied.return_value = True
        self.game_running([4242])
        with patch.object(backend_module, "_wait_for_exit", return_value=False) as wait:
            self.backend.restore()
            self.backend._exit_watch.join(5)
        self.assertFalse(self.backend._exit_watch.is_alive())
        wait.assert_called_once()
        self.backend.store.restore.assert_not_called()

    def test_a_lost_record_asks_for_a_repair(self):
        self.game_running([])
        self.backend.store.applied.return_value = True
        self.backend.store.restore.side_effect = PatchRecordLost("the saved original bytes are damaged")
        self.backend.restore()
        self.assertEqual(self.codes(), ["GAME_FILES_NEED_REPAIR"])

    def test_a_failing_restore_never_raises(self):
        self.game_running([])
        self.backend.store.applied.return_value = True
        self.backend.store.restore.side_effect = PermissionError(13, "denied")
        self.backend.restore()  # logged, the record stays for later

    def test_nothing_to_restore_does_nothing(self):
        self.game_running([])
        self.backend.restore()
        self.backend.store.restore.assert_not_called()

    def test_shutdown_leaves_a_running_games_files_to_the_next_start(self):
        self.game_running([4242])
        self.backend.store.applied.return_value = True
        self.backend.shutdown()
        self.backend.store.restore.assert_not_called()

    def test_shutdown_restores_without_a_game(self):
        self.game_running([])
        self.backend.store.applied.return_value = True
        self.backend.shutdown()
        self.backend.store.restore.assert_called_once()


class StartupTests(BackendCase):
    def store(self):
        store = MagicMock()
        store.applied.return_value = True
        store.restore.return_value = True
        store.applied_skins.return_value = ["1001.fantome"]
        p = patch.object(backend_module, "PatchStore", return_value=store)
        p.start()
        self.addCleanup(p.stop)
        return store

    def test_startup_restores_what_was_left_applied(self):
        self.game_running([])
        store = self.store()
        WadAlignBackend.recover_at_startup()
        store.restore.assert_called_once()

    def test_startup_waits_for_a_running_game_then_restores(self):
        store = self.store()
        pids = iter([[4242], []])
        self.game_running(lambda: next(pids))
        done = threading.Event()
        store.restore.side_effect = lambda **_: done.set() or True
        with patch.object(backend_module, "_wait_for_exit", return_value=True) as wait:
            WadAlignBackend.recover_at_startup()
            self.assertTrue(done.wait(5))
        wait.assert_called_once_with([4242])

    def test_the_old_chunk_cache_is_removed(self):
        self.game_running([])
        cache = self.root / "state" / "cache"
        cache.mkdir(parents=True)
        (cache / "old.chunk").write_bytes(b"WAC1")
        WadAlignBackend.recover_at_startup()
        self.assertFalse(cache.exists())

    def test_startup_never_raises(self):
        with patch.object(backend_module, "PatchStore", side_effect=RuntimeError("boom")):
            WadAlignBackend.recover_at_startup()


class PrepareTests(BackendCase):
    """The selection is built ahead; the threshold then only writes it."""

    def setUp(self):
        super().setUp()
        (self.root / "Game" / "DATA" / "FINAL").mkdir(parents=True)
        self.game_running([])

    def test_the_threshold_writes_the_patch_built_ahead(self):
        builder = self.builder(placed())
        self.backend._prepare_now([self.mods / "1001", self.mods / "a folder mod", self.mods / "missing"])
        self.assertEqual(builder.call_count, 1)
        self.backend.store.apply.assert_not_called()  # nothing written ahead

        self.assertTrue(self.backend.apply_mods(self.mods, ["1001"]))
        self.assertEqual(builder.call_count, 1)  # not built again
        written = self.backend.store.apply.call_args.args[0]
        self.assertIs(written, builder.return_value.patch.return_value)
        self.assertTrue(written.prepared)
        self.assertEqual(written.skins, ["1001"])

    def test_a_patch_built_ahead_is_written_once(self):
        builder = self.builder(placed())
        self.backend._prepare_now([self.mods / "1001"])
        self.backend.apply_mods(self.mods, ["1001"])
        self.backend.apply_mods(self.mods, ["1001"])
        self.assertEqual(builder.call_count, 2)

    def test_other_packages_are_built_at_the_threshold(self):
        with zipfile.ZipFile(self.mods / "1002", "w") as z:
            z.writestr("WAD/Annie.wad.client", b"RW2")
        builder = self.builder(placed())
        self.backend._prepare_now([self.mods / "1001"])
        self.assertTrue(self.backend.apply_mods(self.mods, ["1001", "1002"]))
        self.assertEqual(builder.call_count, 2)

    def test_a_patch_that_no_longer_fits_is_built_again(self):
        builder = self.builder(placed())
        self.backend._prepare_now([self.mods / "1001"])
        self.backend.store.apply.side_effect = [backend_module.PatchError("did the game update?"), None]
        self.assertTrue(self.backend.apply_mods(self.mods, ["1001"]))
        self.assertEqual(builder.call_count, 2)
        self.assertEqual(self.backend.store.apply.call_count, 2)

    def test_nothing_is_built_ahead_while_a_patch_is_applied(self):
        self.backend.store.applied.return_value = True
        builder = self.builder(placed())
        self.backend._prepare_now([self.mods / "1001"])
        builder.assert_not_called()

    def test_the_same_selection_is_built_once(self):
        builder = self.builder(placed())
        self.backend._prepare_now([self.mods / "1001"])
        self.backend._prepare_now([self.mods / "1001"])
        self.assertEqual(builder.call_count, 1)

    def test_the_worker_builds_the_latest_selection_and_stops_with_rose(self):
        built = threading.Event()
        self.backend._prepare_now = lambda packages: (self.assertEqual(packages, [self.mods / "1001"]), built.set())
        self.backend.prepare(lambda: [self.mods / "1001"])
        self.assertTrue(built.wait(5))
        worker = self.backend._prepare_worker
        self.backend._closing = True
        with self.backend._prepare_wake:
            self.backend._prepare_wake.notify_all()
        worker.join(5)
        self.assertFalse(worker.is_alive())


if __name__ == "__main__":
    unittest.main()


class SelectionTests(unittest.TestCase):
    """What the manager builds ahead: the selected skin, then the selected mods."""

    def manager(self, **state):
        from injection.core.manager import InjectionManager
        from state.core.shared_state import SharedState
        shared = SharedState(**state)
        with patch("injection.core.manager.ThresholdManager"):
            manager = InjectionManager(shared_state=shared)
        manager._initialized = True
        manager.injector = MagicMock()
        manager.injector._resolve_zip.return_value = Path("skins/1/1001/1001.fantome")
        return manager, shared

    def test_in_champ_select_the_skin_comes_first(self):
        manager, _ = self.manager(phase="ChampSelect", locked_champ_id=1, last_hovered_skin_id=1001)
        self.assertEqual(manager._selection_packages(), [Path("skins/1/1001/1001.fantome")])

    def test_nothing_is_built_before_champ_select(self):
        manager, _ = self.manager(phase="Lobby", locked_champ_id=1, last_hovered_skin_id=1001)
        self.assertEqual(manager._selection_packages(), [])

    def test_owned_and_default_skins_are_not_injected(self):
        manager, shared = self.manager(phase="ChampSelect", locked_champ_id=1, last_hovered_skin_id=1000)
        self.assertEqual(manager._selection_packages(), [])
        shared.last_hovered_skin_id, shared.owned_skin_ids = 1001, {1001}
        self.assertEqual(manager._selection_packages(), [])

    def test_a_new_selection_wakes_the_build(self):
        manager, shared = self.manager(phase="ChampSelect")
        shared.last_hovered_skin_id = 1001
        shared.last_hovered_skin_id = 1001  # unchanged: no new build
        shared.phase = "InProgress"  # not a selection
        manager.injector.backend.prepare.assert_called_once()
