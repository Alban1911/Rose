
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from injection.mods.mod_source import RoseFile
from injection.mods.storage import ModStorageService
from pengu.communication.message_handler import MessageHandler

# Library ids of mods only LTK Manager held (Rose 1.5.10 and older)
LOST_ID = "d6f841c7-140b-4ac2-a11c-b37e18eb8006"
NIGHT_ID = "799b6c82-8324-4394-a0cf-ddebcd16eba7"
VOICE_ID = "1beee5a2-6fe1-49e1-ba94-9d601ead2a0f"


def write_manifest(path, **mods):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "mods": mods}), encoding="utf-8")


class SavedModSelectionTests(unittest.TestCase):
    """Ezreal has a custom skin and the maps a map, Rose's files; the
    manifests of an older Rose also list maps and a voiceover only LTK
    Manager held, which are not Rose's to inject: the user adds them again"""

    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        root = Path(temp_dir.name)
        self.storage = ModStorageService(root / "mods")
        write_manifest(self.storage.get_champion_dir(81) / ModStorageService.TARGET_METADATA, **{
            "Arcane Ezreal": {"name": "Arcane Ezreal", "targets": [81020]},
        })
        self.skin = self.storage.get_champion_dir(81) / "Arcane Ezreal.fantome"
        with zipfile.ZipFile(self.skin, "w") as archive:
            archive.writestr("WAD/Ezreal.wad.client", b"skin")
        maps = self.storage.mods_root / "maps"
        write_manifest(maps / ModStorageService.CATEGORY_METADATA, **{
            "Night": {"name": "Night", "path": "Night", "ltkId": NIGHT_ID, "shipsLanguageTable": False},
            "Lost": {"name": "Lost", "path": "Lost", "ltkId": LOST_ID, "missing": True},
            "Rift": {"name": "Rift", "path": "Rift"},
        })
        with zipfile.ZipFile(maps / "Rift.fantome", "w") as archive:
            archive.writestr("WAD/Map11.wad.client", b"map")
        write_manifest(self.storage.mods_root / "voiceover" / ModStorageService.CATEGORY_METADATA, **{
            "VO": {"name": "VO", "path": "VO", "ltkId": VOICE_ID},
        })

        self.mods_dir = root / "injection" / "mods"
        self.mods_dir.mkdir(parents=True)
        self.injector = SimpleNamespace(mods_dir=self.mods_dir, _clean_mods_dir=Mock())
        self.handler = MessageHandler.__new__(MessageHandler)
        self.handler.mod_storage = self.storage
        self.handler.injection_manager = SimpleNamespace(injector=self.injector)
        self.handler.skin_scraper = None
        self.handler.port = 50000
        self.handler.shared_state = SimpleNamespace(
            selected_custom_mod=None, selected_map_mod=None, selected_font_mod=None,
            selected_announcer_mod=None, selected_other_mods=[],
        )
        self.sent = []
        self.handler._send_response = lambda message: self.sent.append(json.loads(message))
        self.linked = []
        for target, kwargs in (
            ("injection.mods.mod_source.link_or_extract", {"side_effect": self.link}),
            ("utils.core.mod_historic.write_historic_mod", {}),
            ("utils.core.mod_historic.clear_historic_mod", {}),
            ("utils.core.mod_historic.get_historic_mod", {"return_value": None}),
            ("utils.core.historic.get_historic_skin_for_champion", {"return_value": None}),
            ("pengu.communication.message_handler.get_config_option", {"return_value": "false"}),
        ):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def link(self, source, dest, cache_dir=None):
        self.linked.append(Path(source).name)
        dest.write_bytes(b"linked")

    def select_skin(self, name):
        self.handler._handle_select_skin_mod({
            "championId": 81, "skinId": 81020, "modId": f"skins/81000/{name}.fantome",
        })
        return self.sent[-1]

    def test_a_custom_skin_is_selected_from_its_file(self):
        result = self.select_skin("Arcane Ezreal")

        self.assertTrue(result["success"])
        selected = self.handler.shared_state.selected_custom_mod
        self.assertEqual(selected["source"], RoseFile(self.skin, "Arcane Ezreal"))
        self.assertEqual(selected["relative_path"], "skins/81000/Arcane Ezreal.fantome")

    def test_a_late_pick_leaves_the_running_injection_mods_alone(self):
        """The injection links its mods itself: a pick or unpick made while
        it runs must not empty or change its mods folder"""
        carrier = self.mods_dir / "Ezreal carrier"
        carrier.mkdir()
        (self.mods_dir / "Arcane Ezreal").write_bytes(b"linked")

        self.select_skin("Arcane Ezreal")
        self.handler._handle_select_skin_mod({"championId": 81, "skinId": 81020, "modId": None})
        self.select_skin("Arcane Ezreal")
        self.handler._handle_dismiss_custom_mod({})

        self.injector._clean_mods_dir.assert_not_called()
        self.assertEqual(self.linked, [])
        self.assertEqual(sorted(p.name for p in self.mods_dir.iterdir()), ["Arcane Ezreal", "Ezreal carrier"])
        self.assertIsNone(self.handler.shared_state.selected_custom_mod)
        self.assertEqual([m["success"] for m in self.sent], [True, True, True])

    def test_a_map_only_ltk_manager_held_is_refused(self):
        for map_id in ("maps/Night.fantome", "maps/Lost.fantome"):
            with self.subTest(map_id=map_id), self.assertLogs(level="WARNING") as logs:
                self.handler.handle_message(json.dumps({"type": "select-map", "mapId": map_id}))

            self.assertIsNone(self.handler.shared_state.selected_map_mod)
            self.assertIn("not found", "\n".join(logs.output))
        self.assertEqual(self.linked, [])

    def test_a_map_is_linked_from_its_file(self):
        self.handler.handle_message(json.dumps({"type": "select-map", "mapId": "Rift", "mapData": {"name": "Rift"}}))

        selected = self.handler.shared_state.selected_map_mod
        self.assertEqual(selected["source"], RoseFile(self.storage.mods_root / "maps" / "Rift.fantome", "Rift"))
        self.assertEqual(self.linked, ["Rift.fantome"])

    def test_a_saved_map_only_ltk_manager_held_is_not_restored(self):
        maps = self.storage.list_mods_for_category("maps")

        self.handler._auto_select_historic_mod("map", "maps/Lost.fantome", maps)

        self.assertIsNone(self.handler.shared_state.selected_map_mod)

    def test_another_mod_only_ltk_manager_held_is_refused(self):
        with self.assertLogs(level="WARNING"):
            self.handler._handle_select_other({"otherId": "voiceover/VO.fantome", "otherData": {"id": "voiceover/VO.fantome"}})

        self.assertEqual(self.handler.shared_state.selected_other_mods, [])
        self.assertEqual(self.linked, [])

    def test_the_lists_hold_rose_s_files_only(self):
        self.handler._handle_request_skin_mods({"championId": 81, "skinId": 81020})
        self.handler._handle_request_maps({})

        (skin,) = self.sent[0]["mods"]
        self.assertEqual(skin["modName"], "Arcane Ezreal")
        self.assertFalse({"ltkId", "ltkStamp", "pending"} & set(skin))
        (rift,) = self.sent[1]["maps"]
        self.assertEqual((rift["name"], rift["missing"]), ("Rift", False))
        self.assertFalse({"ltkId", "ltkStamp", "pending", "health", "facts"} & set(rift))


if __name__ == "__main__":
    unittest.main()
