import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from injection.core.injector import SkinInjector
from injection.core.results import NOT_PLACED, NOT_READY, NOT_WRITTEN, InjectionResult
from injection.mods.mod_source import RoseFile
from state import SharedState
from threads.handlers.injection_trigger import InjectionTrigger


class InjectionIsolationTests(unittest.TestCase):
    """A skin whose file is not on the PC (a sync GitHub throttled) kept the
    selected map mod out of the game too: each part of the selection now
    fails alone, except a custom skin mod and the skin it is made for."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        patch('injection.game.game_detector.GameDetector.detect_paths', return_value=(self.root / 'game', None)).start()
        self.addCleanup(patch.stopall)
        self.injector = SkinInjector(self.root / 'injection', self.root / 'skins', self.root / 'game')
        self.injector.backend = MagicMock()
        self.injector.backend.needs_refresh.return_value = False
        self.not_ready = ()  # names the backend leaves out
        self.apply = patch.object(self.injector, '_apply', side_effect=self.answer).start()
        self.historic = patch('utils.core.historic.write_historic_entry').start()
        self.report = patch('injection.core.results.report_issue').start()
        for target, kwargs in (
            ('utils.core.mod_historic.load_mod_historic', {'return_value': {}}),
            ('utils.core.mod_historic.get_historic_mod', {'return_value': None}),
            ('utils.core.historic.write_historic_target', {}),
            ('injection.mods.storage.ModStorageService', {}),
        ):
            patch(target, **kwargs).start()
        self.map_history = patch('utils.core.mod_historic.write_historic_map_mod').start()
        self.other_history = patch('utils.core.mod_historic.write_historic_mod').start()
        self.cleared = patch('utils.core.mod_historic.clear_historic_mod').start()
        self.addCleanup(patch.stopall)

        self.state = SharedState(locked_champ_id=517, last_hovered_skin_id=517053)
        self.trigger = InjectionTrigger(MagicMock(), self.state, SimpleNamespace(injector=self.injector))
        self.force_base = patch.object(self.trigger, '_force_base_skin').start()
        patch.object(self.trigger, '_current_source', side_effect=lambda mod, _storage: mod['source']).start()
        self.state.selected_other_mods = []
        self.state.selected_map_mod = self.mod('maps', 'Winter Rift')

    def answer(self, names, *_, **__):
        return InjectionResult(
            tuple(name for name in names if name not in self.not_ready),
            {name: NOT_READY for name in names if name in self.not_ready})

    def reported(self):
        """What Troubleshooting is told, in one report"""
        self.report.assert_called_once()
        self.assertEqual(self.report.call_args.args[0], 'MODS_NOT_APPLIED')
        return self.report.call_args.args[2].split(': ', 1)[1]

    def package(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('META/info.json', json.dumps({'Name': path.stem}))
        return path

    def mod(self, category, name, **more):
        path = self.package(self.root / 'mods' / category / f'{name}.fantome')
        return {'mod_name': name, 'relative_path': f'{category}/{name}.fantome', 'source': RoseFile.at(path), **more}

    def add_skin(self, skin_id=517053):
        self.package(self.root / 'skins' / '517' / str(skin_id) / f'{skin_id}.fantome')

    def applied(self):
        self.apply.assert_called_once()
        return [Path(name).stem for name in self.apply.call_args.args[0]]

    def inject(self, custom=None):
        if custom is not None:
            self.state.selected_custom_mod = custom
            self.trigger._inject_custom_mod(custom, base_skin_name='skin_517053')
        else:
            self.trigger._inject_other_mods(517053, 517, base_skin_name='skin_517053')

    def test_the_skin_and_the_map_go_together(self):
        self.add_skin()
        self.inject()

        self.assertEqual(self.applied(), ['517053', 'Winter Rift'])
        self.report.assert_not_called()
        self.historic.assert_called_once_with(517, 517053)

    def test_a_missing_skin_leaves_the_map_in(self):
        self.inject()

        self.assertEqual(self.applied(), ['Winter Rift'])
        self.assertIsNotNone(self.state.selected_map_mod)
        self.assertEqual(self.reported(), 'skin 517053 (MISSING)')
        self.historic.assert_not_called()  # the skin was not played
        self.force_base.assert_not_called()

    def test_a_skin_that_cannot_be_linked_leaves_the_map_in(self):
        self.add_skin()
        with patch.object(self.injector, '_link_archive', side_effect=PermissionError('in use')):
            self.inject()

        self.assertEqual(self.applied(), ['Winter Rift'])

    def test_a_custom_mod_goes_out_with_the_skin_it_needs_but_not_the_map(self):
        self.inject(self.mod('skins', 'Recolor', skin_id=517053, champion_id=517))

        self.assertEqual(self.applied(), ['Winter Rift'])
        self.assertEqual(self.reported(), 'Recolor (WITHOUT_SKIN), skin 517053 (MISSING)')

    def test_a_default_skin_that_cannot_be_forced_leaves_the_skin_in(self):
        self.add_skin()
        self.force_base.side_effect = AttributeError('no plugin is connected')
        self.inject()

        self.assertEqual(self.applied(), ['517053', 'Winter Rift'])

    def test_a_deleted_custom_mod_leaves_the_skin_and_the_map_in(self):
        self.add_skin()
        custom = self.mod('skins', 'Recolor', skin_id=517053, champion_id=517)
        (self.root / 'mods' / 'skins' / 'Recolor.fantome').unlink()
        self.inject(custom)

        self.assertEqual(self.applied(), ['517053', 'Winter Rift'])
        self.historic.assert_called_once_with(517, 517053)  # what was played, not the deleted mod

    def test_a_broken_custom_mod_leaves_the_skin_and_the_map_in(self):
        self.add_skin()
        custom = self.mod('skins', 'Recolor', skin_id=517053, champion_id=517)
        custom['source'] = MagicMock(path=None)
        custom['source'].put.side_effect = OSError('damaged')
        self.inject(custom)

        self.assertEqual(self.applied(), ['517053', 'Winter Rift'])

    def test_a_deleted_map_leaves_the_skin_in(self):
        self.add_skin()
        (self.root / 'mods' / 'maps' / 'Winter Rift.fantome').unlink()
        self.inject()

        self.assertEqual(self.applied(), ['517053'])

    def test_nothing_is_applied_when_nothing_is_left(self):
        self.state.selected_map_mod = None
        self.inject()

        self.apply.assert_not_called()

    def test_friends_skins_go_without_ours(self):
        done = self.injector.inject_skin(
            'skin_517053', champion_id=517, extra_mods_callback=lambda _injector: ['party_42'])

        self.assertFalse(done)  # our skin was not applied
        self.assertEqual(done.applied, ('party_42',))
        self.assertEqual(self.reported(), 'skin 517053 (MISSING)')
        self.apply.assert_called_once()
        self.assertEqual(self.apply.call_args.args[0], ['party_42'])

    def test_a_missing_skin_alone_applies_nothing(self):
        self.assertFalse(self.injector.inject_skin('skin_517053', champion_id=517))
        self.apply.assert_not_called()

    def test_a_skin_that_was_not_ready_is_not_remembered_as_played(self):
        """The game of 2026-12-29: only the map went in, and the history and the
        log said the dice's skin had"""
        self.add_skin()
        self.not_ready = ('517053',)
        with self.assertLogs(level='WARNING') as logs:
            self.inject()

        self.historic.assert_not_called()
        self.map_history.assert_called_once_with(11, 'maps/Winter Rift.fantome')
        self.assertEqual(self.reported(), 'skin 517053 (NOT_READY)')
        self.assertTrue(any('PARTLY APPLIED >>> WINTER RIFT <<<' in line for line in logs.output))
        self.assertFalse(any('COMPLETED' in line for line in logs.output))

    def test_a_map_that_was_not_ready_stays_selected_and_remembered(self):
        self.add_skin()
        self.not_ready = ('Winter Rift',)
        self.inject()

        self.historic.assert_called_once_with(517, 517053)
        self.map_history.assert_not_called()  # not written again, nor cleared
        self.cleared.assert_not_called()
        self.assertIsNotNone(self.state.selected_map_mod)
        self.assertEqual(self.reported(), 'Winter Rift (NOT_READY)')

    def test_a_custom_mod_that_was_not_ready_leaves_the_history_as_it_was(self):
        self.add_skin()
        self.not_ready = ('Recolor',)
        self.inject(self.mod('skins', 'Recolor', skin_id=517053, champion_id=517))

        self.historic.assert_not_called()  # neither the mod nor its skin alone

    def test_a_custom_mod_that_went_in_is_remembered(self):
        self.add_skin()
        self.inject(self.mod('skins', 'Recolor', skin_id=517053, champion_id=517))

        self.historic.assert_called_once_with(517, 'path:skins/Recolor.fantome')
        self.report.assert_not_called()

    def test_a_custom_mod_that_brings_the_whole_skin_misses_nothing(self):
        """The mod goes first and takes the skin's place in the game's files"""
        self.add_skin()
        self.apply.side_effect = lambda names, *_, **__: InjectionResult(
            tuple(n for n in names if n != '517053'), {'517053': NOT_PLACED})
        self.inject(self.mod('skins', 'Recolor', skin_id=517053, champion_id=517))

        self.report.assert_not_called()
        self.historic.assert_called_once_with(517, 'path:skins/Recolor.fantome')

    def test_a_custom_mod_without_its_skin_in_time_is_told(self):
        self.add_skin()
        self.not_ready = ('517053',)
        self.inject(self.mod('skins', 'Recolor', skin_id=517053, champion_id=517))

        self.assertEqual(self.reported(), 'skin 517053 (NOT_READY)')

    def test_one_other_mod_left_out_does_not_shorten_the_saved_list(self):
        self.add_skin()
        self.state.selected_other_mods = [self.mod('vfx', 'Sparks'), self.mod('ui', 'Clean HUD')]
        self.not_ready = ('Sparks',)
        self.inject()
        self.other_history.assert_not_called()

        self.not_ready = ()
        self.inject()
        self.other_history.assert_called_once_with('other', ['vfx/Sparks.fantome', 'ui/Clean HUD.fantome'])

    def test_a_map_that_needs_a_refresh_is_kept_for_after_it(self):
        """It was taken for a deleted one, deselected and forgotten"""
        self.add_skin()
        self.injector.backend.needs_refresh.side_effect = lambda path: Path(path).stem == 'Winter Rift'
        self.inject()

        self.assertEqual(self.applied(), ['517053'])
        self.assertIsNotNone(self.state.selected_map_mod)
        self.cleared.assert_not_called()
        self.assertEqual(self.reported(), 'Winter Rift (NEEDS_REFRESH)')

    def test_nothing_written_is_not_reported_twice(self):
        """The backend said why (the game was already running)"""
        self.add_skin()
        self.apply.side_effect = lambda names, *_, **__: InjectionResult.nothing(names, NOT_WRITTEN)
        with self.assertLogs(level='ERROR') as logs:
            self.inject()

        self.report.assert_not_called()
        self.historic.assert_not_called()
        self.assertTrue(any('CUSTOM MOD INJECTION FAILED' in line for line in logs.output))

    def test_an_owned_skin_without_its_archive_is_not_missing(self):
        self.injector.inject_skin('skin_517053', champion_id=517, owned=True)

        self.report.assert_not_called()  # the client shows it


if __name__ == '__main__':
    unittest.main()
