import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from injection.core.manager import InjectionManager
from injection.core.results import NOT_READY, InjectionResult
from injection.mods.mod_source import RoseFile
from state import SharedState
from threads.utilities.loadout_ticker import LoadoutTicker
from ui.handlers.historic_mode_handler import HistoricModeHandler
from ui.handlers.randomization_handler import RandomizationHandler


class FakeBackend:
    """Builds ahead at once what it is asked for, and applies only that: what
    was never asked for ahead is not ready."""

    last_injection_timing = None

    def __init__(self, *_):
        self.ready = set()
        self.asked = []

    def plan_base(self, *_, **__):
        pass

    def needs_refresh(self, _path):
        return False

    def prepare(self, packages):
        names = [Path(p).stem for p in packages()]
        if names and (not self.asked or self.asked[-1] != names):
            self.asked.append(names)
            self.ready = set(names)

    def apply_mods(self, _mods_dir, names, **_):
        return InjectionResult(tuple(n for n in names if n in self.ready),
                               {n: NOT_READY for n in names if n not in self.ready})


class InlineThread:
    def __init__(self, target=None, **_):
        self.target = target

    def start(self):
        self.target()


class ChampSelectTests(unittest.TestCase):
    """From the dice to the history, through the loadout countdown"""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.history = {}
        for target, kwargs in {
            "injection.core.injector.WadAlignBackend": {"new": FakeBackend},
            "injection.core.injector.get_classic_skins_dir": {"return_value": self.root / "classic"},
            "injection.mods.storage.get_user_data_dir": {"return_value": self.root},
            "utils.core.historic.get_historic_skin_for_champion": {"side_effect": self.history.get},
            "utils.core.historic.write_historic_entry": {"side_effect": self.history.__setitem__},
            "utils.core.mod_historic.load_mod_historic": {"return_value": {}},
            "utils.core.mod_historic.write_historic_map_mod": {},
            "injection.game.game_detector.GameDetector.detect_paths": {"return_value": (self.root / "game", None)},
            "injection.core.manager.ThresholdManager": {"return_value": MagicMock(
                injection_threshold=0.0, refresh=MagicMock(return_value=0.0))},
        }.items():
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        reporter = patch("injection.core.results.report_issue")
        self.report = reporter.start()
        self.addCleanup(reporter.stop)

        for skin_id in (895001, 895011, 895021):
            self.package(self.root / "skins" / "895" / str(skin_id) / f"{skin_id}.fantome")
        names = {895000: "Nilah", 895001: "Star Guardian", 895011: "Coven", 895021: "Ink"}
        self.scraper = SimpleNamespace(get_chromas_for_skin=lambda _id: [], cache=SimpleNamespace(
            champion_id=895, champion_name="Nilah", chroma_id_map={}, is_loaded_for_champion=lambda _c: True,
            get_skin_by_id=lambda i: {"skinName": names.get(i, "")},
            skins=[{"skinId": i, "skinName": n} for i, n in names.items()]))
        self.state = SharedState(phase="ChampSelect", current_map_id=11)
        self.state.selected_other_mods = []
        self.state.ui_skin_thread = MagicMock()
        self.manager = InjectionManager(
            self.root / "injection", self.root / "skins", self.root / "game", self.state, self.scraper)
        self.manager._ensure_initialized()
        self.backend = self.manager.injector.backend
        path = self.package(self.root / "mods" / "maps" / "Winter Rift.fantome")
        self.state.selected_map_mod = {
            "mod_name": "Winter Rift", "relative_path": "maps/Winter Rift.fantome", "source": RoseFile.at(path)}
        self.state.locked_champ_id = 895
        self.state.last_hovered_skin_id = 895021

    @staticmethod
    def package(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("META/info.json", "{}")
        return path

    def roll(self, skin_id=895011):
        dice = RandomizationHandler(self.state, self.scraper)
        lcu = MagicMock()
        with patch("ui.handlers.randomization_handler.random.choice",
                   side_effect=lambda options: next(o for o in options if o.get("skinId") == skin_id)):
            if not dice.handle_dice_click_disabled(self.state.last_hovered_skin_id):
                dice.force_base_skin_and_randomize(lcu)

    def countdown(self, during=None, once_resolved=None):
        """The loadout countdown, to its end; what the backend applied.
        *once_resolved*: called right after the threshold named the skin."""
        self.state.phase = "FINALIZATION"
        self.state.skin_write_ms = 60
        self.state.current_ticker, self.state.loadout_countdown_active = 1, True
        self.state.loadout_t0, self.state.loadout_left0_ms = time.monotonic(), 120
        given = []
        apply = self.backend.apply_mods

        def applied(mods_dir, names, **kwargs):
            if during:
                during()  # clicked right as the injection runs
            result = apply(mods_dir, names, **kwargs)
            given.append(result)
            return result
        self.backend.apply_mods = applied
        ticker = LoadoutTicker(MagicMock(ok=True, session={}), self.state, 1000, 0, 1,
                               injection_manager=self.manager, skin_scraper=self.scraper)
        ticker.injection_trigger._force_base_skin = MagicMock()
        if once_resolved:
            resolve = ticker.skin_name_resolver.resolve_injection_name

            def resolved(*args):
                name = resolve(*args)
                once_resolved()
                return name
            ticker.skin_name_resolver.resolve_injection_name = resolved
        ticker.run()
        self.assertEqual(len(given), 1)
        return given[0]

    def test_the_dices_skin_is_built_ahead_and_injected_with_the_map(self):
        self.roll()
        self.assertEqual(self.backend.asked[-1], ["895011", "Winter Rift"])
        result = self.countdown()

        self.assertEqual((result.applied, result.left_out), (("895011", "Winter Rift"), {}))
        self.assertEqual(self.history, {895: 895011})
        self.report.assert_not_called()

    def test_the_historic_skin_is_built_ahead(self):
        self.history[895] = 895001
        self.state.last_hovered_skin_id = 895000
        HistoricModeHandler(self.state).check_and_activate(895000)

        self.assertEqual(self.backend.asked[-1], ["895001", "Winter Rift"])
        self.assertEqual(self.countdown().left_out, {})

    def test_cancelling_the_dice_goes_back_to_the_skin_shown(self):
        self.roll()
        RandomizationHandler(self.state, self.scraper).cancel()
        self.assertEqual(self.backend.asked[-1], ["895021", "Winter Rift"])
        self.assertEqual(self.countdown().applied, ("895021", "Winter Rift"))
        self.assertEqual(self.history, {895: 895021})

    def test_the_dice_rolled_while_the_injection_runs_changes_nothing_of_it(self):
        """What is injected, told and remembered is what the threshold took"""
        result = self.countdown(during=self.roll)

        self.assertIn("895021", {*result.applied, *result.left_out})
        self.assertNotIn("895011", {*result.applied, *result.left_out})
        self.assertNotEqual(self.history.get(895), 895011)

    def test_the_dice_rolled_as_the_threshold_reads_the_selection(self):
        """Read twice, the name was the skin shown and the rest the dice's"""
        self.state.owned_skin_ids = {895011}  # the dice's needs no archive
        result = self.countdown(once_resolved=self.roll)

        self.assertEqual({*result.applied, *result.left_out}, {"895021", "Winter Rift"})

    def test_nothing_is_built_ahead_once_the_threshold_took_the_selection(self):
        """The random skin is cleared after its injection, and the client may
        still report skins: asked for then, a build would find this game's
        patch applied, and could take it for an earlier game's"""
        self.state.selected_map_mod = None
        self.roll()
        asked = len(self.backend.asked)
        with patch("threads.handlers.injection_trigger.threading.Thread", InlineThread), \
                patch("ui.core.user_interface.get_user_interface"):
            self.countdown()
        self.assertFalse(self.state.random_mode_active)
        self.state.last_hovered_skin_id = 895001
        self.assertEqual(len(self.backend.asked), asked)

        self.state.last_hover_written = False  # the next champ select
        self.state.phase = "ChampSelect"
        self.state.last_hovered_skin_id = 895021
        self.assertEqual(self.backend.asked[-1], ["895021"])

    def test_a_skin_that_is_late_is_told_and_not_remembered(self):
        self.backend.ready = {"Winter Rift"}
        self.backend.prepare = lambda _packages: None
        self.assertEqual(self.countdown().left_out, {"895021": NOT_READY})

        self.assertEqual(self.history, {})
        self.assertEqual(self.report.call_args.args[2],
                         "Not applied in this game: Nilah 895021 (NOT_READY)")


if __name__ == "__main__":
    unittest.main()
