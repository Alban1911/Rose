import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock

from state import SharedState
from threads.handlers.swiftplay_handler import SwiftplayHandler

ANIVIA = 34


class SwiftplayCategoryModTests(unittest.TestCase):
    """Map, font, announcer and other mods picked in champ select must be
    injected in Swiftplay too, skin selected or not (issue #641): the
    category-mod path is independent from the per-champion skin tracking."""

    def setUp(self):
        self.lcu = MagicMock()
        self.lcu.get_swiftplay_dual_champion_selection.return_value = None
        self.handler = SwiftplayHandler(self.lcu, SharedState())
        self.handler.injection_manager = MagicMock()
        self.injector = self.handler.injection_manager.injector
        self.tracking = self.handler.state.swiftplay_skin_tracking

    @staticmethod
    def _picked_mod(name, folder_name):
        """A map/font/announcer/other pick whose source has no saved path:
        _current_source returns it as-is, with no ModStorageService lookup."""
        source = MagicMock()
        source.path = None
        source.put.return_value = folder_name
        return {"mod_name": name, "source": source}, source

    def test_announcer_mod_injected_without_any_tracked_skin(self):
        announcer, source = self._picked_mod("Dreamybull announcer", "announcer_folder")
        self.handler.state.selected_announcer_mod = announcer

        self.handler.trigger_swiftplay_injection()

        self.assertTrue(self.handler._injection_triggered)
        self.assertEqual(self.handler.state.swiftplay_extracted_mods, ["announcer_folder"])
        source.put.assert_called_once_with(self.injector.mods_dir)

    def test_map_font_and_other_mods_are_all_injected(self):
        map_mod, map_source = self._picked_mod("Map pack", "map_folder")
        font_mod, font_source = self._picked_mod("Font pack", "font_folder")
        other_mod, other_source = self._picked_mod("VFX pack", "other_folder")
        self.handler.state.selected_map_mod = map_mod
        self.handler.state.selected_font_mod = font_mod
        self.handler.state.selected_other_mods = [other_mod]

        self.handler.trigger_swiftplay_injection()

        self.assertEqual(
            set(self.handler.state.swiftplay_extracted_mods),
            {"map_folder", "font_folder", "other_folder"},
        )
        map_source.put.assert_called_once()
        font_source.put.assert_called_once()
        other_source.put.assert_called_once()

    def test_category_mod_injected_alongside_a_tracked_skin(self):
        self.tracking[ANIVIA] = 34062
        announcer, _source = self._picked_mod("Dreamybull announcer", "announcer_folder")
        self.handler.state.selected_announcer_mod = announcer
        with TemporaryDirectory() as folder:
            archive = Path(folder) / "anivia.fantome"
            archive.touch()
            self.injector._resolve_zip.return_value = archive
            self.injector._link_archive.return_value = archive

            self.handler.trigger_swiftplay_injection()

        self.assertEqual(
            set(self.handler.state.swiftplay_extracted_mods),
            {archive.name, "announcer_folder"},
        )

    def test_a_mod_needing_a_refresh_is_skipped_not_injected(self):
        announcer, source = self._picked_mod("Dreamybull announcer", "announcer_folder")
        source.path = "skins/announcer/mod.fantome"
        self.injector.backend.needs_refresh.return_value = True
        self.handler.state.selected_announcer_mod = announcer

        self.handler.trigger_swiftplay_injection()

        source.put.assert_not_called()
        self.assertFalse(self.handler._injection_triggered)

    def test_nothing_selected_still_skips_injection(self):
        self.handler.trigger_swiftplay_injection()

        self.assertFalse(self.handler._injection_triggered)
        self.assertEqual(self.handler.state.swiftplay_extracted_mods, [])


if __name__ == '__main__':
    unittest.main()
