import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from injection.core.results import InjectionResult
from injection.core.selection import remembered_custom_mod
from injection.mods.mod_source import RoseFile
from injection.mods.storage import ModStorageService
from state import SharedState
from state.core.selection import read_selection
from threads.handlers.injection_trigger import InjectionTrigger


class CustomModInjectionCase(unittest.TestCase):
    """A custom mod injection with its manager and injector mocked"""

    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)

        self.manager = MagicMock()
        self.injector = self.manager.injector
        self.injector.mods_dir = self.root / "mods"
        self.injector._apply.side_effect = lambda names, **_: InjectionResult(tuple(names))

        state = SimpleNamespace(
            locked_champ_id=103,
            hovered_champ_id=None,
            selected_map_mod=None,
            selected_font_mod=None,
            selected_announcer_mod=None,
            selected_other_mods=None,
            selected_other_mod=None,
            selected_custom_mod=None,
            party_manager=None,
        )
        self.trigger = InjectionTrigger(lcu=MagicMock(), state=state, injection_manager=self.manager)
        self.trigger._force_base_skin = MagicMock()

    def custom_mod(self, mod_path):
        return {
            "mod_name": "Mod",
            "source": RoseFile(mod_path, "Mod"),
            "skin_id": 103001,
            "champion_id": 103,
        }

    def inject(self, custom_mod, **kwargs):
        self.trigger._inject_custom_mod(custom_mod, **kwargs)


class CustomModInjectionTests(CustomModInjectionCase):
    """A custom mod injection applies its mods only when it has them all"""

    def test_a_missing_carrier_archive_applies_nothing(self):
        self.injector._resolve_zip.return_value = None
        self.inject(self.custom_mod(self.root / "Mod"), base_skin_name="skin_103001")
        self.injector._apply.assert_not_called()

    def test_a_missing_mod_source_applies_nothing(self):
        self.inject(self.custom_mod(self.root / "deleted"))
        self.injector._apply.assert_not_called()

    def test_nothing_to_inject_applies_nothing(self):
        self.inject({"skin_id": 103001})
        self.injector._apply.assert_not_called()

    def test_an_error_applies_nothing(self):
        mod_source = self.root / "Mod"
        mod_source.mkdir()
        with patch("injection.mods.mod_source.link_or_extract", side_effect=OSError("locked")):
            self.inject(self.custom_mod(mod_source))
        self.injector._apply.assert_not_called()

    def test_a_prepared_injection_is_applied(self):
        mod_source = self.root / "Mod"
        mod_source.mkdir()

        def link(source, dest, cache_dir=None):
            dest.mkdir(parents=True)

        with patch("injection.mods.mod_source.link_or_extract", side_effect=link), \
                patch("utils.core.mod_historic.write_historic_mod"), \
                patch("utils.core.historic.write_historic_entry"), \
                patch("utils.core.historic.write_historic_target"):
            self.inject(self.custom_mod(mod_source))
        self.injector._apply.assert_called_once()


class CustomModBaseSkinTests(CustomModInjectionCase):
    """The default skin a carrier replaces is forced before the mods are
    extracted, while the champ select still accepts it (issue #422)"""

    def setUp(self):
        super().setUp()
        self.events = []
        archive = self.root / "103001.fantome"
        archive.write_bytes(b"skin")
        self.injector._resolve_zip.return_value = archive

        def link_archive(zp):
            self.events.append("link carrier")
            linked = self.root / "mods" / "103001"
            linked.parent.mkdir(parents=True, exist_ok=True)
            linked.write_bytes(Path(zp).read_bytes())
            return linked

        self.injector._link_archive.side_effect = link_archive
        self.trigger._force_base_skin.side_effect = lambda skin_id: self.events.append(f"force {skin_id}")
        self.trigger.state.selected_font_mod = {"mod_name": "Font", "source": RoseFile(self.root / "Font", "Font")}
        (self.root / "Font").mkdir()

    def link(self, source, dest, cache_dir=None):
        self.events.append(f"link {Path(source).name}")
        dest.mkdir(parents=True, exist_ok=True)

    def test_the_default_skin_is_forced_before_any_mod_is_extracted(self):
        with patch("injection.mods.mod_source.link_or_extract", side_effect=self.link), \
                patch("utils.core.mod_historic.write_historic_mod"), \
                patch("utils.core.historic.write_historic_entry"):
            self.inject({"skin_id": 103001, "champion_id": 103},
                        base_skin_name="skin_103001")

        self.assertEqual(self.events, ["force 103000", "link carrier", "link Font"])
        self.injector._apply.assert_called_once()

    def test_the_custom_mod_goes_before_its_carrier(self):
        """The build places the first first: the files both change are the
        custom mod's (as in the selection built ahead)"""
        (self.root / "Mod").mkdir()
        with patch("injection.mods.mod_source.link_or_extract", side_effect=self.link), \
                patch("utils.core.mod_historic.write_historic_mod"), \
                patch("utils.core.historic.write_historic_entry"), \
                patch("utils.core.historic.write_historic_target"):
            self.inject(self.custom_mod(self.root / "Mod"), base_skin_name="skin_103001")
        names = self.injector._apply.call_args.args[0]
        self.assertEqual(names[:2], ["Mod", "103001"])
        self.assertEqual(names[2:], ["Font"])

    def test_a_missing_carrier_forces_nothing(self):
        self.injector._resolve_zip.return_value = None
        self.inject({"skin_id": 103001, "champion_id": 103},
                    base_skin_name="skin_103001")

        self.trigger._force_base_skin.assert_not_called()

    def test_an_owned_skin_is_not_forced(self):
        with patch("injection.mods.mod_source.link_or_extract", side_effect=self.link), \
                patch("utils.core.mod_historic.write_historic_mod"):
            self.inject({"skin_id": 103001, "champion_id": 103})

        self.trigger._force_base_skin.assert_not_called()


class SavedModInjectionTests(CustomModInjectionCase):
    """Saved mods are Rose's files, linked into the injection's mods folder"""

    def test_a_saved_font_is_linked_beside_the_custom_skin(self):
        custom = self.root / "Mod"
        custom.mkdir()
        font = self.root / "Font.fantome"
        font.write_bytes(b"PK\x05\x06" + bytes(18))
        self.trigger.state.selected_font_mod = {"mod_name": "Font", "source": RoseFile.at(font)}
        linked = []

        def link(source, dest, cache_dir=None):
            linked.append(Path(source).name)
            dest.mkdir(parents=True)

        with patch("injection.mods.mod_source.link_or_extract", side_effect=link), \
                patch("utils.core.mod_historic.write_historic_mod"), \
                patch("utils.core.historic.write_historic_entry"), \
                patch("utils.core.historic.write_historic_target"):
            self.inject(self.custom_mod(custom))

        self.assertEqual(self.injector._apply.call_args.args[0], ["Mod", "Font"])
        self.assertEqual(linked, ["Mod", "Font.fantome"])

    def saved_custom_mod(self, historic="skins/103000/Mod.fantome", copy="Mod.fantome"):
        """The custom skin the last game saved for Ahri (*historic*), as the
        trigger restores it; *copy* is its file in Rose"""
        storage = ModStorageService(self.root / "library")
        manifest = storage.get_champion_dir(103) / ModStorageService.TARGET_METADATA
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"version": 1, "mods": {
            "Mod": {"name": "Mod", "targets": [103001]},
        }}), encoding="utf-8")
        if copy:
            (manifest.parent / copy).write_bytes(b"PK\x05\x06" + bytes(18))
        with patch("injection.mods.storage.ModStorageService", return_value=storage), \
                patch("utils.core.historic.get_historic_skin_for_champion", return_value=f"path:{historic}"), \
                patch("utils.core.historic.get_historic_target_for_champion", return_value=None):
            return remembered_custom_mod(read_selection(SharedState(
                locked_champ_id=103, last_hovered_skin_id=103001)), None), manifest.parent

    def test_a_saved_custom_skin_is_restored_from_its_file(self):
        selection, folder = self.saved_custom_mod()

        self.assertEqual(selection["source"], RoseFile(folder / "Mod.fantome", "Mod"))
        self.assertEqual(selection["relative_path"], "skins/103000/Mod.fantome")

    def test_a_saved_custom_skin_whose_file_is_gone_is_not_restored(self):
        selection, _ = self.saved_custom_mod(copy=None)

        self.assertIsNone(selection)


if __name__ == "__main__":
    unittest.main()
