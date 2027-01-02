"""The injection backend's choices: what it applies, when it refuses, when it restores.

The game's files and processes are stand-ins: nothing here touches League.
"""
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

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
        # A build takes no time here: every ask reads the process list again
        # (in a game, an answer serves for GAME_CHECK_EVERY_S)
        every = patch.object(backend_module, "GAME_CHECK_EVERY_S", 0.0)
        every.start()
        self.addCleanup(every.stop)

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
        self.game_running(lambda *_: next(pids, [4242]))
        self.builder(placed())
        self.assertFalse(self.backend.apply_mods(self.mods, ["1001"]))
        self.backend.store.apply.assert_not_called()

    def test_the_write_is_cancelled_if_the_game_appears(self):
        pids = iter([[], [], [4242]])
        self.game_running(lambda *_: next(pids, [4242]))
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


class HostPrefetchTests(BackendCase):
    def test_the_big_host_wads_are_copied_ahead_for_the_current_map(self):
        final = self.root / "Game" / "DATA" / "FINAL"
        (final / "Maps" / "Shipping").mkdir(parents=True)
        (final / "Global.wad.client").write_bytes(b"global")
        (final / "Maps" / "Shipping" / "Map11.wad.client").write_bytes(b"map")
        self.game_running([])
        done = threading.Event()
        seen = []

        def prefetch(paths):
            seen.extend(Path(p) for p in paths)
            done.set()

        with patch.object(self.backend.shadow, "prefetch_paths", side_effect=prefetch):
            self.backend.prefetch_hosts()
            self.assertTrue(done.wait(5))
        self.assertEqual(seen, [final / "Global.wad.client",
                                final / "Maps" / "Shipping" / "Map11.wad.client"])

    def test_no_host_wad_is_copied_while_the_game_runs(self):
        self.game_running([4242])
        with patch.object(self.backend.shadow, "prefetch_paths") as prefetch:
            self.backend.prefetch_hosts()
        prefetch.assert_not_called()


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
        self.game_running(lambda *_: next(pids))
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
        self.game_running(lambda *_: next(pids))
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

    def second_mod(self):
        with zipfile.ZipFile(self.mods / "1002", "w") as z:
            z.writestr("WAD/Annie.wad.client", b"RW2")

    def test_a_mod_selected_too_late_leaves_the_game_what_was_ready(self):
        """A build of seconds would end after the game started: with nothing"""
        self.second_mod()
        builder = self.builder(placed())
        self.backend._prepare_now([self.mods / "1001"])
        self.assertTrue(self.backend.apply_mods(self.mods, ["1001", "1002"]))
        self.assertEqual(builder.call_count, 1)  # not built at the threshold
        written = self.backend.store.apply.call_args.args[0]
        self.assertIs(written, builder.return_value.patch.return_value)
        self.assertEqual(written.skins, ["1001"])

    def test_a_patch_holding_a_deselected_mod_is_never_written(self):
        self.second_mod()
        both, alone = placed(("1001", "1002")), placed()
        builder = self.builder(both, alone)
        self.backend._prepare_now([self.mods / "1001", self.mods / "1002"])
        self.assertTrue(self.backend.apply_mods(self.mods, ["1001"]))
        self.assertEqual(builder.call_count, 2)  # built for the selection as it is
        self.assertIs(self.backend.store.apply.call_args.args[0], alone.patch.return_value)

    def test_the_biggest_ready_part_of_the_selection_is_written(self):
        self.second_mod()
        with zipfile.ZipFile(self.mods / "1003", "w") as z:
            z.writestr("WAD/Annie.wad.client", b"RW3")
        one, two = placed(), placed(("1001", "1002"))
        self.builder(one, two)
        self.backend._prepare_now([self.mods / "1001"])
        self.backend._prepare_now([self.mods / "1001", self.mods / "1002"])
        self.assertTrue(self.backend.apply_mods(self.mods, ["1001", "1002", "1003"]))
        written = self.backend.store.apply.call_args.args[0]
        self.assertIs(written, two.patch.return_value)
        self.assertEqual(written.skins, ["1001", "1002"])
        self.assertEqual(self.backend._ready_parts, [])  # nothing is kept for another game

    def test_a_ready_part_of_another_map_is_not_this_games(self):
        self.second_mod()
        builder = self.builder(placed())
        self.backend._prepare_now([self.mods / "1001"])
        self.backend.map_id_source = lambda: 12
        self.assertTrue(self.backend.apply_mods(self.mods, ["1001", "1002"]))
        self.assertEqual(builder.call_count, 2)

    def first_meeting(self, fits, patches, placing_anew=None):
        """Builders for a skin (1001) that has no placement kept around the
        other selected mods, in the order a build ahead makes them: the
        attempt from kept placements, which comes short; the skin alone; the
        skin and the mods in *fits* beside it; the whole selection anew
        (*placing_anew*(builder) is called as it places the skin).
        *patches*: the skin's alone, the skin's and what fits, the whole selection's."""
        made = []

        def make(final_dir, map_id, **kwargs):
            b = MagicMock(cancelled=kwargs.get("cancelled"))
            b.is_champion_package.side_effect = lambda p: Path(p).name == "1001"
            b.add_base.side_effect = lambda packages: [True] * len(packages)
            # The first builder only reads kept placements back
            b.add.side_effect = lambda package, anew=bool(made), last=len(made) == 3: (
                placing_anew(b) if last and placing_anew else None, anew)[1]
            b.add_kept.side_effect = lambda p: Path(p).name in ("1001", *fits)
            b.patch.return_value = patches[min(len(made), 3) - 1].patch.return_value if made else None
            made.append(b)
            return b

        return made, [patch.object(backend_module, "PatchBuilder", side_effect=make),
                      patch.object(backend_module, "planned_for", return_value=True),
                      patch("injection.wadalign.plans.shared_plans"),
                      patch.object(backend_module, "shared_game_index")]

    def test_the_skin_is_ready_before_a_selection_of_seconds_is_built(self):
        """Whatever is selected next to the skin in the last seconds, the skin is ready"""
        self.second_mod()
        skin, floor, whole = placed(), placed(), placed(("1001", "1002"))
        made, patches = self.first_meeting((), (skin, floor, whole))
        with patches[0], patches[1], patches[2], patches[3]:
            self.backend._prepare_now([self.mods / "1001", self.mods / "1002"])
            self.assertEqual(len(made), 4)
            self.assertEqual([p.patch for p in self.backend._ready_parts], [skin.patch.return_value])
            self.assertIs(self.backend._prepared.patch, whole.patch.return_value)
            # The font is deselected at the last moment, another selected: only the skin is ready
            with zipfile.ZipFile(self.mods / "1003", "w") as z:
                z.writestr("WAD/UI.wad.client", b"RW3")
            self.assertTrue(self.backend.apply_mods(self.mods, ["1001", "1003"]))
        written = self.backend.store.apply.call_args.args[0]
        self.assertIs(written, skin.patch.return_value)
        self.assertEqual(written.skins, ["1001"])

    def beside_the_skin(self):
        """1003 fits beside the skin, 1002 does not: built ahead, the whole selection still is not"""
        self.second_mod()
        with zipfile.ZipFile(self.mods / "1003", "w") as z:
            z.writestr("WAD/UI.wad.client", b"RW3")
        skin, floor, whole = placed(), placed(), placed(("1001", "1002", "1003"))
        made, patches = self.first_meeting(("1003",), (skin, floor, whole))
        with patches[0], patches[1], patches[2], patches[3]:
            self.backend._prepare_now([self.mods / "1001", self.mods / "1002", self.mods / "1003"])
        self.backend._prepared = None
        return skin, floor

    def test_the_mods_that_fit_beside_the_skin_are_ready_with_it(self):
        _skin, floor = self.beside_the_skin()
        builder = self.builder(placed())
        self.assertTrue(self.backend.apply_mods(self.mods, ["1001", "1002", "1003"]))
        builder.assert_not_called()
        written = self.backend.store.apply.call_args.args[0]
        self.assertIs(written, floor.patch.return_value)
        self.assertEqual(written.skins, ["1001", "1003"])

    def test_one_of_them_deselected_at_the_last_moment_leaves_the_skin_ready(self):
        skin, _floor = self.beside_the_skin()
        builder = self.builder(placed())
        self.assertTrue(self.backend.apply_mods(self.mods, ["1001", "1002"]))  # 1003 is not wanted any more
        builder.assert_not_called()
        written = self.backend.store.apply.call_args.args[0]
        self.assertIs(written, skin.patch.return_value)
        self.assertEqual(written.skins, ["1001"])

    def test_with_nothing_ready_the_threshold_writes_what_the_kept_placements_give(self):
        """A build of seconds would end after the game started"""
        self.second_mod()
        made = []

        def make(final_dir, map_id, **kwargs):
            b = MagicMock(skins=["1001"])
            b.is_champion_package.side_effect = lambda p: Path(p).name == "1001"
            b.add_base.side_effect = lambda packages: [True] * len(packages)
            b.add.return_value = False  # the skin has no placement kept around 1002
            b.add_kept.side_effect = lambda p: Path(p).name == "1001"
            b.patch.return_value = placed().patch.return_value
            made.append(b)
            return b

        with patch.object(backend_module, "PatchBuilder", side_effect=make):
            self.assertTrue(self.backend.apply_mods(self.mods, ["1001", "1002"]))
        self.assertEqual(len(made), 2)  # read back twice, never built anew
        made[1].add.assert_not_called()
        written = self.backend.store.apply.call_args.args[0]
        self.assertIs(written, made[1].patch.return_value)
        self.assertEqual(written.skins, ["1001"])

    def test_a_ready_part_with_the_skin_goes_before_a_bigger_one_without(self):
        self.second_mod()
        with zipfile.ZipFile(self.mods / "1003", "w") as z:
            z.writestr("WAD/UI.wad.client", b"RW3")
        packages = [self.mods / "1001", self.mods / "1002", self.mods / "1003"]
        key = backend_module._packages_key(packages, 11)
        skin, others = placed(), placed(("1002", "1003"))
        self.backend._ready_parts = [
            backend_module._Prepared(key, others.patch.return_value, [1, 2], 0),
            backend_module._Prepared((key[0], key[1], "floor"), skin.patch.return_value, [0], 1),
        ]
        builder = self.builder(placed())
        self.assertTrue(self.backend.apply_mods(self.mods, ["1001", "1002", "1003"]))
        self.assertEqual(builder.call_count, 0)
        written = self.backend.store.apply.call_args.args[0]
        self.assertIs(written, skin.patch.return_value)
        self.assertEqual(written.skins, ["1001"])

    def test_a_selection_placed_together_before_is_built_once(self):
        """Its placements are read back: no floor is needed for a build of milliseconds"""
        self.second_mod()
        builder = self.builder(placed(("1001", "1002")))
        self.backend._prepare_now([self.mods / "1001", self.mods / "1002"])
        self.assertEqual(builder.call_count, 1)
        self.assertEqual(self.backend._ready_parts, [])
        self.assertIsNotNone(self.backend._prepared)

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

    def stop_worker(self):
        worker = self.backend._prepare_worker
        self.backend._closing = True
        with self.backend._prepare_wake:
            self.backend._prepare_wake.notify_all()
        worker.join(5)

    def test_a_newer_selection_stops_the_build_under_way(self):
        """It would hold the game's files up to the threshold, for nothing."""
        self.backend._prepare_now = lambda packages: None
        self.addCleanup(self.stop_worker)
        self.backend._preparing_key = (11, ((1, 2, 3),))  # another selection is being built
        self.backend.prepare(lambda: [self.mods / "1001"])
        self.assertTrue(self.backend._prepare_superseded.is_set())

    def test_the_selection_under_way_asked_for_again_goes_on(self):
        self.backend._prepare_now = lambda packages: None
        self.addCleanup(self.stop_worker)
        self.backend._preparing_key = backend_module._packages_key([self.mods / "1001"], 11)
        self.backend.prepare(lambda: [self.mods / "1001"])
        self.assertFalse(self.backend._prepare_superseded.is_set())

    def test_a_mod_put_back_lets_the_build_under_way_go_on(self):
        """Deselected, then selected again: the selection being built is the one wanted"""
        self.second_mod()
        self.backend._prepare_now = lambda packages: None
        self.addCleanup(self.stop_worker)
        self.backend._preparing_key = backend_module._packages_key([self.mods / "1001", self.mods / "1002"], 11)
        self.backend.prepare(lambda: [self.mods / "1001"])
        self.assertTrue(self.backend._prepare_superseded.is_set())
        self.backend.prepare(lambda: [self.mods / "1001", self.mods / "1002"])
        self.assertFalse(self.backend._prepare_superseded.is_set())

    def test_a_deselected_mod_lets_the_skin_being_placed_finish(self):
        """Seconds of work that the smaller selection reads back: kept, not thrown away.
        Another mod selected is another build: that one stops it at once."""
        self.second_mod()
        with zipfile.ZipFile(self.mods / "1003", "w") as z:
            z.writestr("WAD/UI.wad.client", b"RW3")
        seen = []

        def while_the_skin_is_placed_anew(builder):
            self.backend.prepare(lambda: [self.mods / "1001"])  # 1002 is deselected
            seen.append(builder.cancelled())
            self.backend.prepare(lambda: [self.mods / "1001", self.mods / "1003"])  # another is selected
            seen.append(builder.cancelled())

        made, patches = self.first_meeting(
            (), (placed(), placed(), placed(("1001", "1002"))), while_the_skin_is_placed_anew)
        self.backend._prepare_worker = MagicMock()  # prepare only notes the selection here
        with patches[0], patches[1], patches[2], patches[3]:
            self.backend._prepare_now([self.mods / "1001", self.mods / "1002"])
        self.assertEqual(seen, [False, True])
        self.assertIsNone(self.backend._prepared)  # no patch of a selection that is not wanted any more
        made[3].patch.assert_not_called()

    def test_the_threshold_waits_for_a_build_that_only_reads_placements_back(self):
        """A mod put back half a second before the game: its build of
        milliseconds gives the whole selection, where a ready part lacks a mod.
        One that places a package anew is not waited for."""
        self.second_mod()
        seen = []

        def while_the_skin_is_placed_anew(builder):
            self.backend._prepare_hurry.set()  # the threshold, with a part ready
            seen.append(builder.cancelled())

        made, patches = self.first_meeting(
            (), (placed(), placed(), placed(("1001", "1002"))), while_the_skin_is_placed_anew)
        with patches[0], patches[1], patches[2], patches[3]:
            self.backend._prepare_now([self.mods / "1001", self.mods / "1002"])
        self.assertEqual(seen, [True])
        self.backend._prepare_hurry.clear()

        # Reading back: the threshold's hurry does not call it off
        self.backend._prepared = None
        reading = self.builder(placed(("1001", "1002")))
        self.backend._prepare_hurry.set()
        self.backend._prepare_now([self.mods / "1001", self.mods / "1002"])
        self.assertFalse(reading.call_args.kwargs["cancelled"]())
        self.assertIsNotNone(self.backend._prepared)

    def test_the_threshold_hurries_the_build_of_its_selection_when_a_part_is_ready(self):
        self.second_mod()
        packages = [self.mods / "1001", self.mods / "1002"]
        key = backend_module._packages_key(packages, 11)
        self.backend._ready_parts = [backend_module._Prepared((key[0], key[1], "skin"), placed().patch.return_value, [0], 1)]
        self.backend._preparing_key = key
        hurried = []
        real_clear = self.backend._prepare_hurry.clear
        self.backend._prepare_hurry.clear = lambda: (hurried.append(self.backend._prepare_hurry.is_set()), real_clear())
        self.builder(placed())
        self.assertTrue(self.backend.apply_mods(self.mods, ["1001", "1002"]))
        self.assertEqual(hurried, [True])
        self.assertFalse(self.backend._prepare_cancel.is_set())

    def test_a_build_ahead_is_called_off_by_a_newer_selection_only_while_it_runs(self):
        builder = self.builder(placed())
        self.backend._prepare_superseded.set()  # left by a build that was replaced
        self.backend._prepare_now([self.mods / "1001"])
        called_off = builder.call_args.kwargs["cancelled"]
        self.assertFalse(called_off())  # this one is the newer selection
        self.backend._prepare_superseded.set()
        self.assertTrue(called_off())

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


class AddedModTests(BackendCase):
    """A mod just added is placed alone, then with the mods selected for every
    game: its first game only reads placements back."""

    def setUp(self):
        super().setUp()
        self.game_running([])
        self.package = self.mods / "1001"
        kept = backend_module.KeptPlacement(True, True, [], 1.0)
        for name, kwargs in (("place_and_keep", {"return_value": kept}), ("place_around_selected", {})):
            p = patch.object(backend_module, name, **kwargs)
            setattr(self, name, p.start())
            self.addCleanup(p.stop)

    def test_it_is_placed_around_the_selected_mods_on_the_map_played(self):
        selected = lambda map_id: [self.mods / "font"]  # noqa: E731
        self.backend._base_wanted = selected
        with patch.object(backend_module, "game_maps", return_value=[11, 12, 30]), \
                patch.object(backend_module.threading, "Thread") as thread:
            result = self.backend.place_now(self.package)
            self.assertTrue(result.placed)
            args = self.place_around_selected.call_args.args
            self.assertEqual((args[1], args[2], args[4]), (self.package, selected, [11]))
            thread.call_args.kwargs["target"]()  # the other maps, in the background
        args = self.place_around_selected.call_args.args
        self.assertEqual((args[1], args[2], args[4]), (self.package, selected, [12, 30]))

    def test_nothing_selected_for_every_game_places_it_alone(self):
        self.backend.place_now(self.package)
        self.place_and_keep.assert_called_once()
        self.place_around_selected.assert_not_called()

    def test_a_mod_that_does_not_place_is_not_placed_again(self):
        self.backend._base_wanted = lambda map_id: [self.mods / "font"]
        self.place_and_keep.return_value = backend_module.KeptPlacement(False, False, ["left out"], 1.0)
        self.backend.place_now(self.package)
        self.place_around_selected.assert_not_called()

    def test_a_failure_around_the_selected_mods_keeps_what_placing_alone_gave(self):
        self.backend._base_wanted = lambda map_id: [self.mods / "font"]
        self.place_around_selected.side_effect = RuntimeError("no slots")
        self.assertTrue(self.backend.place_now(self.package).placed)


class PlaceAroundSelectedTests(BackendCase):
    def setUp(self):
        super().setUp()
        self.final = self.root / "Game" / "DATA" / "FINAL"
        self.skin, self.font = self.mods / "1001", self.mods / "font.fantome"
        with zipfile.ZipFile(self.font, "w") as z:
            z.writestr("WAD/UI.wad.client", b"RW")
        p = patch.object(backend_module, "game_maps", return_value=[11, 12])
        p.start()
        self.addCleanup(p.stop)

    def builders(self, champion=lambda p: Path(p).name == "1001", group_places=True):
        made = []

        def make(final_dir, map_id, **kwargs):
            b = MagicMock(map_id=map_id)
            b.is_champion_package.side_effect = champion
            b.add_base.return_value = [group_places]  # whether each of the group placed
            b.add.return_value = True
            made.append(b)
            return b

        p = patch.object(backend_module, "PatchBuilder", side_effect=make)
        p.start()
        self.addCleanup(p.stop)
        return made

    def test_a_champions_mod_is_placed_with_the_group_on_every_map(self):
        made = self.builders()
        backend_module.place_around_selected(self.final, self.skin, lambda m: [self.skin, self.font])
        around = [b for b in made if b.add.called]
        self.assertEqual([b.map_id for b in around], [11, 12])
        for b in around:
            b.add_base.assert_called_once_with([self.font])  # the group, without the mod itself
            b.add.assert_called_once_with(self.skin)
            b.patch.assert_called_once()  # the map's BIN as they all leave it

    def test_only_the_maps_asked_for(self):
        made = self.builders()
        backend_module.place_around_selected(self.final, self.skin, lambda m: [self.font], maps=[12])
        self.assertEqual({b.map_id for b in made}, {12})

    def test_a_mod_of_the_group_itself_is_left_to_the_group(self):
        made = self.builders()
        backend_module.place_around_selected(self.final, self.font, lambda m: [self.font])
        self.assertFalse(any(b.add.called or b.add_base.called for b in made))

    def test_nothing_is_placed_where_no_group_is_selected_or_places(self):
        made = self.builders(group_places=False)
        backend_module.place_around_selected(self.final, self.skin, lambda m: [self.font] if m == 11 else [])
        self.assertFalse(any(b.add.called for b in made))


class WatchGameTests(BackendCase):
    """The patch is taken out the moment the game process exits, whatever ends
    it; never before a game that is still to load it."""

    def setUp(self):
        super().setUp()
        p = patch.object(backend_module, "_restore_after_exit")
        self.after_exit = p.start()
        self.addCleanup(p.stop)
        self.backend.store.applied.return_value = True

    def watched(self):
        watch = self.backend._exit_watch
        if watch is not None:
            watch.join(5)
        return self.after_exit.call_args_list

    def test_a_running_game_is_waited_for(self):
        self.game_running([4242])
        self.backend.watch_game()
        (call,) = self.watched()
        self.assertEqual(call.args[:2], (self.backend.store, [4242]))
        self.backend.store.restore.assert_not_called()  # not while it runs

    def test_nothing_is_taken_out_before_the_game_has_started(self):
        self.game_running([])
        self.backend.watch_game()
        self.assertEqual(self.watched(), [])
        self.backend.store.restore.assert_not_called()

    def test_nothing_applied_is_nothing_to_watch(self):
        self.backend.store.applied.return_value = False
        self.game_running([4242])
        self.backend.watch_game()
        self.assertEqual(self.watched(), [])

    def test_one_watch_at_a_time(self):
        self.game_running([4242])
        release = threading.Event()
        self.after_exit.side_effect = lambda *a: release.wait(5)
        self.backend.watch_game()
        self.backend.watch_game()
        release.set()
        self.assertEqual(len(self.watched()), 1)


class LoadedRestoreTests(BackendCase):
    """Once the game has loaded the skin, the game's own files go back while
    it still runs, before Riot Vanguard checks them during the match."""

    def setUp(self):
        super().setUp()
        self.backend.store.applied.return_value = True

    def test_without_a_game_the_files_are_restored_at_once(self):
        self.game_running([])
        self.assertTrue(self.backend.restore_loaded_game())
        self.backend.store.restore.assert_called_once()

    def test_a_running_game_that_lets_go_gets_its_files_back_at_once(self):
        self.game_running([4242])
        self.assertTrue(self.backend.restore_loaded_game())
        self.backend.store.restore.assert_called_once()
        self.assertEqual(self.backend.store.restore.call_args.kwargs["lock_timeout"], 0.0)
        self.assertIsNone(self.backend._loaded_watch)

    def test_files_the_game_holds_are_retried_while_it_runs(self):
        self.game_running([4242])
        done = threading.Event()
        calls = []

        def restore(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return False  # the game still holds its WADs
            done.set()
            return True

        self.backend.store.restore.side_effect = restore
        with patch.object(backend_module, "LOADED_RESTORE_RETRY_S", 0.01):
            self.assertFalse(self.backend.restore_loaded_game())
            watch = self.backend._loaded_watch
            self.assertTrue(done.wait(5))
            watch.join(5)
        self.assertFalse(watch.is_alive())
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[1].get("quiet"))

    def test_the_loading_screen_is_waited_out_before_restoring(self):
        self.game_running([4242])
        done = threading.Event()
        self.backend.store.restore.side_effect = lambda **_: done.set() or True
        with patch.object(backend_module, "LOADED_RESTORE_RETRY_S", 0.01):
            self.assertFalse(self.backend.restore_loaded_game(delay=0.05))
            watch = self.backend._loaded_watch
            self.backend.store.restore.assert_not_called()
            self.assertTrue(done.wait(5))
            watch.join(5)
        self.assertFalse(watch.is_alive())
        self.backend.store.restore.assert_called_once()

    def test_closing_rose_stops_the_loaded_retries(self):
        self.game_running([4242])
        self.backend.store.restore.return_value = False
        with patch.object(backend_module, "LOADED_RESTORE_RETRY_S", 0.01):
            self.backend.restore_loaded_game()
            watch = self.backend._loaded_watch
            self.backend.shutdown()
            watch.join(5)
        self.assertFalse(watch.is_alive())

    def test_the_loading_screen_is_not_cut_short_without_a_game_process_yet(self):
        """InProgress can arrive before the game process exists: the patch must
        not be taken out before the game has had time to load it (issue #654)."""
        self.game_running([])
        done = threading.Event()
        self.backend.store.restore.side_effect = lambda **_: done.set() or True
        self.assertFalse(self.backend.restore_loaded_game(delay=0.05))
        watch = self.backend._loaded_watch
        self.backend.store.restore.assert_not_called()
        self.assertTrue(done.wait(5))
        watch.join(5)
        self.assertFalse(watch.is_alive())

    def test_the_game_watched_at_start_is_restored_after_its_loading_screen(self):
        """The current game was just added to the games seen by watch_game: it
        is not a leftover from an earlier game, so it keeps its skin while it loads."""
        self.game_running([4242])
        done = threading.Event()
        self.backend.store.restore.side_effect = lambda **_: done.set() or True
        with patch.object(backend_module, "_restore_after_exit"), \
                patch.object(backend_module, "_process_id", side_effect=lambda pid: (pid, 100.0)):
            self.backend.watch_game()
        self.assertFalse(self.backend.restore_loaded_game(delay=0.05))
        watch = self.backend._loaded_watch
        self.backend.store.restore.assert_not_called()
        self.assertTrue(done.wait(5))
        watch.join(5)
        self.assertFalse(watch.is_alive())
        self.assertTrue(self.backend.store.restore.call_args.kwargs.get("quiet"))


class NeedsRefreshTests(BackendCase):
    """Nothing is prepared at startup: a stored mod whose kept placement is not
    for this game version is told as needing a refresh, which the user asks for."""

    def setUp(self):
        super().setUp()
        (self.root / "Game" / "DATA" / "FINAL").mkdir(parents=True)
        self.game_running([])
        self.planned = False
        for target, kwargs in (
            (backend_module, {"attribute": "planned_everywhere", "side_effect": lambda *a: self.planned}),
            (backend_module, {"attribute": "shared_game_index"}),
        ):
            p = patch.object(target, **kwargs)
            setattr(self, kwargs["attribute"], p.start())
            self.addCleanup(p.stop)
        p = patch("injection.wadalign.plans.shared_plans")
        p.start()
        self.addCleanup(p.stop)

    def test_a_mod_with_no_placement_for_this_game_needs_a_refresh(self):
        self.assertTrue(self.backend.needs_refresh(self.mods / "1001"))
        self.planned = True
        self.backend._refresh_memo.clear()
        self.assertFalse(self.backend.needs_refresh(self.mods / "1001"))

    def test_the_answer_is_remembered_until_the_mod_is_placed(self):
        self.backend.needs_refresh(self.mods / "1001")
        self.backend.needs_refresh(self.mods / "1001")
        self.assertEqual(self.planned_everywhere.call_count, 1)
        self.planned = True
        with patch.object(backend_module, "place_and_keep",
                          return_value=backend_module.KeptPlacement(True, True, [], 1.0)):
            self.backend.place_now(self.mods / "1001")
        self.assertFalse(self.backend.needs_refresh(self.mods / "1001"))

    def test_what_is_no_package_or_is_gone_needs_none(self):
        self.assertFalse(self.backend.needs_refresh(self.mods / "a folder mod"))
        self.assertFalse(self.backend.needs_refresh(self.mods / "missing"))

    def test_startup_places_no_stored_mod(self):
        (self.root / "Game" / "DATA" / "FINAL" / "Global.wad.client").write_bytes(b"RW")
        with patch.object(backend_module, "place_and_keep") as placed, \
                patch.object(backend_module, "stored_mods", return_value=[self.mods / "1001"]):
            backend_module.prepare_game(self.root / "Game", lambda text, percent: None)
            self.backend.plan_base(lambda map_id: [self.mods / "1001"], start=False)
        placed.assert_not_called()
        self.assertIsNone(self.backend._planning)


class LeftoverGameTests(BackendCase):
    """A game whose process never exited (stuck in the background) is not the
    next game: Rose used to refuse every later injection as if the game had
    already started, and kept the first game's patch applied (issue #615)."""

    OLD = (4242, 100.0)

    def setUp(self):
        super().setUp()
        self.processes = [(4242, "League of Legends.exe"), (7, "explorer.exe")]
        self.started = {4242: 100.0}
        self.real_after_exit = backend_module._restore_after_exit
        for target, kwargs in (
            ("utils.system.process_list.running_processes", {"side_effect": lambda: list(self.processes)}),
            ("injection.core.backend._process_id",
             {"side_effect": lambda pid: (pid, self.started[pid]) if pid in self.started else None}),
            ("injection.core.backend._restore_after_exit", {}),
        ):
            p = patch(target, **kwargs)
            mock = p.start()
            self.addCleanup(p.stop)
            if target.endswith("_restore_after_exit"):
                self.after_exit = mock
        (self.root / "Game" / "DATA" / "FINAL").mkdir(parents=True)
        # Game 1 ran with a patch: Rose watches its process
        self.backend.store.applied.return_value = True
        self.backend.watch_game()
        self.backend._exit_watch.join(5)

    def test_a_game_that_never_exited_is_not_the_next_game(self):
        builder = self.builder(placed())
        with self.assertLogs("tracer", level="WARNING") as logs:
            self.assertTrue(self.backend.apply_mods(self.mods, ["1001"]))
        self.assertIn("A game from earlier still runs in the background (PID 4242)", "\n".join(logs.output))
        self.backend.store.restore.assert_called()  # the first game's patch, taken out
        self.backend.store.apply.assert_called_once_with(builder.return_value.patch.return_value,
                                                         lock_timeout=5.0, cancelled=ANY)
        self.assertNotIn("INJECTION_GAME_RUNNING", self.codes())

    def test_a_new_game_process_still_counts(self):
        self.processes.append((5151, "League of Legends.exe"))
        self.started[5151] = 200.0
        self.builder(placed())
        self.assertFalse(self.backend.apply_mods(self.mods, ["1001"]))
        self.assertIn("INJECTION_GAME_RUNNING", self.codes())

    def test_a_pid_windows_gave_again_is_a_new_game(self):
        self.started[4242] = 300.0  # the old one exited, a new process got its PID
        self.builder(placed())
        self.assertFalse(self.backend.apply_mods(self.mods, ["1001"]))
        self.assertIn("INJECTION_GAME_RUNNING", self.codes())

    def test_the_next_game_is_watched_beside_the_leftover(self):
        self.processes.append((5151, "League of Legends.exe"))
        self.started[5151] = 200.0
        release = threading.Event()
        self.after_exit.side_effect = lambda *a: release.wait(5)
        self.backend.watch_game()  # the watch of game 1 waits for 4242 forever
        release.set()
        self.backend._exit_watch.join(5)
        last = self.after_exit.call_args
        self.assertEqual(last.args[1], [5151])
        self.assertEqual(last.args[3], frozenset({self.OLD}))

    def test_after_the_next_game_its_patch_goes_back_without_waiting_for_the_leftover(self):
        with patch.object(backend_module, "_wait_for_exit", return_value=True), \
                patch.object(backend_module, "_restore", return_value=True) as restore:
            self.real_after_exit(self.backend.store, [5151], None, frozenset({self.OLD}))
        restore.assert_called_once()

    def test_the_build_ahead_takes_the_earlier_patch_out_first(self):
        applied = [True]
        self.backend.store.applied.side_effect = lambda: applied[0]
        self.backend.store.restore.side_effect = lambda **_: applied.__setitem__(0, False) or True
        builder = self.builder(placed())
        self.backend._prepare_now([self.mods / "1001"])
        self.backend.store.restore.assert_called_once()
        self.assertEqual(builder.call_count, 1)  # built ahead from the game's own files

    def test_files_the_leftover_holds_are_reported_as_its(self):
        self.backend.store.restore.side_effect = backend_module.WadLocked("Map11.wad.client is in use")
        self.builder(placed())
        self.assertFalse(self.backend.apply_mods(self.mods, ["1001"]))
        self.assertEqual(self.codes(), ["INJECTION_OLD_GAME_RUNNING"])

    def test_a_game_that_exited_is_forgotten(self):
        self.processes = [(7, "explorer.exe")]
        self.assertEqual(self.backend.leftover_games(), frozenset())
        self.processes.append((4242, "League of Legends.exe"))  # its PID again, for a new game
        self.started[4242] = 400.0
        self.assertEqual(self.backend.leftover_games(), frozenset())
        self.assertEqual(self.backend._games_seen, set())


class GameCheckTests(unittest.TestCase):
    """One injection asks whether the game runs before each WAD: the process
    list is not read again for each."""

    def asks(self, answers):
        p = patch.object(backend_module, "_game_pids", side_effect=answers)
        mock = p.start()
        self.addCleanup(p.stop)
        return mock

    def test_an_answer_serves_for_a_moment(self):
        pids = self.asks([[]])
        with patch.object(backend_module, "GAME_CHECK_EVERY_S", 60.0):
            check = backend_module._GameCheck()
            self.assertEqual([check.may_run() for _ in range(5)], [False] * 5)
        self.assertEqual(pids.call_count, 1)

    def test_an_old_answer_is_asked_again(self):
        pids = self.asks([[], [4242]])
        with patch.object(backend_module, "GAME_CHECK_EVERY_S", 0.0):
            check = backend_module._GameCheck()
            self.assertEqual([check.may_run(), check.may_run()], [False, True])
        self.assertEqual(pids.call_count, 2)

    def test_a_game_that_was_seen_stays_seen(self):
        pids = self.asks([[4242], []])
        with patch.object(backend_module, "GAME_CHECK_EVERY_S", 0.0):
            check = backend_module._GameCheck()
            self.assertEqual([check.may_run(), check.may_run()], [True, True])
        self.assertEqual(pids.call_count, 1)

    def test_no_process_list_counts_as_a_game(self):
        self.asks([None])
        self.assertTrue(backend_module._GameCheck().may_run())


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

    def test_a_custom_skin_goes_before_the_skin_it_is_put_on(self):
        """As in the injection: the files both change are the custom skin's"""
        from injection.mods.mod_source import RoseFile

        with tempfile.TemporaryDirectory() as tmp:
            custom, font = Path(tmp) / "custom.fantome", Path(tmp) / "font.fantome"
            custom.write_bytes(b"x")
            font.write_bytes(b"x")
            manager, shared = self.manager(phase="ChampSelect", locked_champ_id=1, last_hovered_skin_id=1001)
            shared.selected_custom_mod = {"source": RoseFile(custom, "custom")}
            shared.selected_font_mod = {"source": RoseFile(font, "font")}
            self.assertEqual(manager._selection_packages(),
                             [custom, Path("skins/1/1001/1001.fantome"), font])
            shared.last_hovered_skin_id = 1000  # the default skin: no carrier
            self.assertEqual(manager._selection_packages(), [custom, font])

    def test_nothing_is_built_before_champ_select(self):
        manager, _ = self.manager(phase="Lobby", locked_champ_id=1, last_hovered_skin_id=1001)
        self.assertEqual(manager._selection_packages(), [])

    def test_friends_skins_are_built_ahead_after_our_own(self):
        """Party Mode: the injection adds them, so the patch built ahead holds them"""
        from party.integration.injection_hook import PartyInjectionHook

        manager, shared = self.manager(phase="ChampSelect", locked_champ_id=1, last_hovered_skin_id=1001)
        shared.party_manager = MagicMock(enabled=True)
        friends = [Path("skins/11/11002/11002.fantome"), Path("skins/22/22003/22003.fantome")]
        with patch.object(PartyInjectionHook, "is_enabled", return_value=True), \
                patch.object(PartyInjectionHook, "party_packages", return_value=friends) as asked:
            self.assertEqual(manager._selection_packages(), [Path("skins/1/1001/1001.fantome")] + friends)
            asked.assert_called_once_with(manager.injector)
        shared.party_manager.enabled = False
        self.assertEqual(manager._selection_packages(), [Path("skins/1/1001/1001.fantome")])

    def test_a_party_that_cannot_be_read_leaves_our_own_selection(self):
        from party.integration.injection_hook import PartyInjectionHook

        manager, shared = self.manager(phase="ChampSelect", locked_champ_id=1, last_hovered_skin_id=1001)
        shared.party_manager = MagicMock(enabled=True)
        with patch.object(PartyInjectionHook, "is_enabled", side_effect=RuntimeError("relay state")):
            self.assertEqual(manager._selection_packages(), [Path("skins/1/1001/1001.fantome")])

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

    def test_a_skins_own_champion_is_used_to_resolve_it_during_an_exchange(self):
        manager, _ = self.manager(phase="ChampSelect", locked_champ_id=35, last_hovered_skin_id=157055)
        manager._selection_packages()
        manager.injector._resolve_zip.assert_called_once_with("skin_157055", champion_id=157)

    def test_swiftplay_prepares_the_extracted_mods_not_one_hovered_skin(self):
        manager, _ = self.manager(phase="ChampSelect", is_swiftplay_mode=True,
                                  locked_champ_id=35, last_hovered_skin_id=157055)
        manager.injector.mods_dir = Path("mods")
        manager.prepare_selection("last_hovered_skin_id")
        manager.injector._resolve_zip.assert_not_called()
        manager.injector.backend.prepare.assert_not_called()

        manager.prepare_swiftplay_mods(["35023", "157055"])
        prepare = manager.injector.backend.prepare
        self.assertEqual(prepare.call_count, 1)
        self.assertEqual(prepare.call_args.args[0](),
                         [Path("mods/35023"), Path("mods/157055")])
