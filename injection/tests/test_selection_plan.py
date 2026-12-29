import itertools
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from injection.core.backend import _packages_key
from injection.core.manager import InjectionManager
from injection.core.results import InjectionResult
from injection.core.selection import injection_name, skin_plan
from injection.mods.mod_source import RoseFile
from injection.mods.storage import ModStorageService
from state import SharedState
from state.core.selection import read_selection
from threads.handlers.injection_trigger import InjectionTrigger
from threads.utilities.skin_name_resolver import SkinNameResolver

CHROMAS = {895012: {"skinId": 895011}, 895022: {"skinId": 895021}}


def make_state(**fields):
    state = SharedState()
    state.selected_other_mods = []
    for name, value in fields.items():
        setattr(state, name, value)
    return state


class PreparedIsWhatTheThresholdAsksForTests(unittest.TestCase):
    """The patch built ahead serves only when it holds the very packages the
    threshold asks for: for every kind of selection, both must agree. The
    manager, injector, resolver and trigger are the real ones, on real files."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.history, self.targets = {}, {}
        for target, kwargs in {
            "utils.core.historic.get_historic_skin_for_champion": {"side_effect": lambda c: self.history.get(c)},
            "utils.core.historic.get_historic_target_for_champion": {"side_effect": lambda c: self.targets.get(c)},
            "utils.core.historic.write_historic_entry": {},
            "utils.core.historic.write_historic_target": {},
            "utils.core.historic.clear_historic_entry": {},
            "utils.core.mod_historic.load_mod_historic": {"side_effect": lambda: self.remembered},
            "utils.core.mod_historic.write_historic_mod": {},
            "utils.core.mod_historic.write_historic_map_mod": {},
            "utils.core.mod_historic.clear_historic_mod": {},
            "utils.core.mod_historic.get_historic_mod": {"return_value": None},
            "injection.mods.storage.get_user_data_dir": {"return_value": self.root},
            "injection.core.injector.get_classic_skins_dir": {"return_value": self.root / "classic"},
            "injection.core.results.report_issue": {},
            "injection.game.game_detector.GameDetector.detect_paths": {"return_value": (self.root / "game", None)},
            "injection.core.manager.ThresholdManager": {"return_value": MagicMock(
                injection_threshold=0.0, refresh=MagicMock(return_value=0.0))},
        }.items():
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.remembered = {}
        backend = patch("injection.core.injector.WadAlignBackend")
        backend.start()
        self.addCleanup(backend.stop)

        for path in ("skins/895/895001/895001", "skins/895/895011/895011", "skins/895/895011/895012/895012",
                     "skins/895/895021/895021", "skins/895/895021/895022/895022", "skins/517/517053/517053",
                     "classic/60895/895021/895021"):
            self.package(self.root / f"{path}.fantome")

    def package(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("META/info.json", json.dumps({"Name": str(path)}))
        return path

    def mod(self, category, name, **more):
        path = self.package(self.root / "mods" / category / f"{name}.fantome")
        return {"mod_name": name, "relative_path": f"{category}/{name}.fantome", "source": RoseFile.at(path), **more}

    def custom_mod(self, skin_id=895021):
        return self.mod(f"skins/{skin_id}", "Recolor", skin_id=skin_id, champion_id=895)

    def ask_both(self, outdated=(), friends=(), **state):
        """The packages built ahead and those the injection is given, as the
        backend compares them, and the injection's names."""
        state = make_state(phase="FINALIZATION", locked_champ_id=895, current_map_id=11, **state)
        scraper = SimpleNamespace(cache=SimpleNamespace(chroma_id_map=CHROMAS))
        manager = InjectionManager(self.root / "injection", self.root / "skins", self.root / "game", state, scraper)
        manager._ensure_initialized()
        injector = manager.injector
        injector.backend = MagicMock()
        injector.backend.needs_refresh.side_effect = lambda path: Path(path).stem in outdated
        manager._party_packages = lambda: list(friends)
        given = []

        def apply(names, *_args, **_kwargs):
            given.append((names, _packages_key([injector.mods_dir / name for name in names], 11)))
            return InjectionResult(tuple(names))
        injector._apply = apply

        ahead = manager._selection_packages()
        trigger = InjectionTrigger(MagicMock(ok=True, session={}), state, manager, scraper)
        trigger._force_base_skin = trigger._force_owned_skin = MagicMock()
        if friends:
            link = [RoseFile(path, f"party_{i}") for i, path in enumerate(friends)]
            hook = MagicMock()
            hook.return_value.is_enabled.return_value = hook.return_value.has_party_skins.return_value = True
            hook.return_value.prepare_party_mods.side_effect = lambda inj: [f.put(inj.mods_dir) for f in link]
            state.party_manager = MagicMock(enabled=True)
            party = patch("party.integration.injection_hook.PartyInjectionHook", hook)
        else:
            party = patch("time.sleep")
        name = SkinNameResolver(state, scraper).resolve_injection_name()
        with party, patch("threading.Thread", InlineThread):
            trigger.trigger_injection(name, 1)
        asked_ahead = _packages_key(ahead, 11) if ahead else None
        return asked_ahead, given[0][1] if given else None, given[0][0] if given else []

    def assert_same(self, names, **selection):
        ahead, threshold, given = self.ask_both(**selection)
        self.assertEqual(ahead, threshold)
        self.assertEqual(given, names)

    def test_every_way_to_choose_a_skin_with_every_way_to_choose_mods(self):
        shown = dict(last_hovered_skin_id=895021)
        base = dict(last_hovered_skin_id=895000)
        skins = {
            "shown": shown,
            "default": base,
            "chroma": dict(last_hovered_skin_id=895022, selected_chroma_id=895022),
            "chroma picked, skin still shown": dict(shown, selected_chroma_id=895022),
            "random": dict(shown, random_mode_active=True, random_skin_id=895011),
            "random chroma": dict(shown, random_mode_active=True, random_skin_id=895012),
            "random over the default": dict(base, random_mode_active=True, random_skin_id=895011),
            "historic": dict(base, historic_mode_active=True, historic_skin_id=895011),
            "historic chroma": dict(base, historic_mode_active=True, historic_skin_id=895012),
            "owned": dict(shown, owned_skin_ids={895021}),
            "chroma owned with its skin": dict(
                last_hovered_skin_id=895022, selected_chroma_id=895022, owned_skin_ids={895021, 895022}),
            "chroma owned without its skin": dict(
                last_hovered_skin_id=895022, selected_chroma_id=895022, owned_skin_ids={895022}),
            "random, owned": dict(shown, random_mode_active=True, random_skin_id=895011, owned_skin_ids={895011}),
            "of another champion": dict(last_hovered_skin_id=517053),
            "not on this PC": dict(last_hovered_skin_id=895031),
            "random, not on this PC": dict(shown, random_mode_active=True, random_skin_id=895031),
        }
        mods = {
            "no mod": {},
            "map": dict(selected_map_mod=self.mod("maps", "Winter Rift")),
            "map, font, two others": dict(
                selected_map_mod=self.mod("maps", "Winter Rift"), selected_font_mod=self.mod("fonts", "Serif"),
                selected_other_mods=[self.mod("vfx", "Sparks"), self.mod("ui", "Clean HUD")]),
            "custom skin": dict(selected_custom_mod=self.custom_mod()),
            "custom skin and map": dict(
                selected_custom_mod=self.custom_mod(), selected_map_mod=self.mod("maps", "Winter Rift")),
            "custom skin of a skin not on this PC": dict(
                selected_custom_mod=self.custom_mod(895031), selected_map_mod=self.mod("maps", "Winter Rift")),
        }
        checked = 0
        for (skin, skin_fields), (mod, mod_fields) in itertools.product(skins.items(), mods.items()):
            for friends in ((), (self.root / "skins/517/517053/517053.fantome",)):
                with self.subTest(skin=skin, mods=mod, friends=bool(friends)):
                    ahead, threshold, _ = self.ask_both(friends=friends, **skin_fields, **mod_fields)
                    if skin == "of another champion":
                        self.assertIsNone(threshold)  # refused: nothing is asked for
                        continue
                    self.assertEqual(ahead, threshold)
                    checked += 1
        self.assertEqual(checked, (len(skins) - 1) * len(mods) * 2)

    def test_the_dice_with_a_map(self):
        """The game of 2026-12-29: the skin shown was built ahead, not the dice's"""
        self.assert_same(["895011", "Winter Rift"], last_hovered_skin_id=895021, random_mode_active=True,
                         random_skin_id=895011, selected_map_mod=self.mod("maps", "Winter Rift"))

    def test_a_remembered_custom_skin(self):
        self.custom_mod()
        self.history[895], self.targets[895] = "path:skins/895021/Recolor.fantome", 895021
        for label, fields in {
            "Historic mode": dict(last_hovered_skin_id=895000, historic_mode_active=True,
                                  historic_skin_id="path:skins/895021/Recolor.fantome"),
            "its skin shown": dict(last_hovered_skin_id=895021),
        }.items():
            with self.subTest(label):
                self.assert_same(["Recolor", "895021", "Winter Rift"], **fields,
                                 selected_map_mod=self.mod("maps", "Winter Rift"))
        with self.subTest("another skin shown"):
            self.assert_same(["895011"], last_hovered_skin_id=895011)

    def test_a_remembered_custom_skin_that_is_gone_leaves_its_skin(self):
        path = "path:skins/895021/Deleted.fantome"
        self.history[895] = path
        self.assert_same(["895021"], last_hovered_skin_id=895000, historic_mode_active=True, historic_skin_id=path)

    def test_remembered_mods_nobody_picked_in_this_session(self):
        for category, name in (("fonts", "Serif"), ("vfx", "Sparks")):
            self.mod(category, name)
            (self.root / "mods" / category / ModStorageService.CATEGORY_METADATA).write_text(
                json.dumps({"mods": {name: {"name": name, "path": name}}}), encoding="utf-8")
        self.remembered = {"font": "fonts/Serif.fantome", "vfx": ["vfx/Sparks.fantome", "vfx/Deleted.fantome"]}
        self.assert_same(["895011", "Serif", "Sparks"], last_hovered_skin_id=895021, random_mode_active=True,
                         random_skin_id=895011)

    def test_a_mod_that_needs_a_refresh_is_in_neither(self):
        self.assert_same(["895021", "Serif"], outdated=("Winter Rift",), last_hovered_skin_id=895021,
                         selected_map_mod=self.mod("maps", "Winter Rift"), selected_font_mod=self.mod("fonts", "Serif"))
        self.assert_same(["895021"], outdated=("Recolor",), last_hovered_skin_id=895021,
                         selected_custom_mod=self.custom_mod())

    def test_rift_classic_takes_its_own_archives(self):
        fields = dict(current_game_mode="JADE", last_hovered_skin_id=895021)
        self.assert_same(["895021"], **fields)
        self.assert_same(["895021", "Winter Rift"], **fields, selected_map_mod=self.mod("maps", "Winter Rift"))
        self.assert_same(["Winter Rift"], current_game_mode="JADE", last_hovered_skin_id=895011,
                         selected_map_mod=self.mod("maps", "Winter Rift"))  # no Classic version


class InlineThread:
    def __init__(self, target=None, **_):
        self.target = target

    def start(self):
        self.target()


class SkinPlanTests(unittest.TestCase):
    def plan(self, **state):
        return skin_plan(read_selection(make_state(locked_champ_id=895, **state)), CHROMAS)

    def test_the_archive_is_named_for_the_effective_skin(self):
        for skin_id, name in ((895011, "skin_895011"), (895012, "chroma_895012")):
            selection = read_selection(SharedState(last_hovered_skin_id=895021, random_mode_active=True,
                                                   random_skin_id=skin_id))
            self.assertEqual(injection_name(selection, CHROMAS), name)
        self.assertIsNone(injection_name(read_selection(SharedState()), CHROMAS))

    def test_an_owned_skin_is_shown_by_the_client(self):
        plan = self.plan(last_hovered_skin_id=895021, owned_skin_ids={895021}, selected_font_mod={"mod_name": "Serif"})
        self.assertEqual((plan.archive, plan.force_owned), (None, 895021))

    def test_a_custom_mod_on_an_owned_skin_takes_no_carrier(self):
        plan = self.plan(last_hovered_skin_id=895021, owned_skin_ids={895021},
                         selected_custom_mod={"skin_id": 895021, "champion_id": 895})
        self.assertEqual((plan.archive, plan.force_owned), (None, 895021))


if __name__ == "__main__":
    unittest.main()
