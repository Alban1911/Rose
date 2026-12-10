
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


class SavedModCase(unittest.TestCase):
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
            # The saved selection these tests write is a file of their own, never the user's
            ("utils.core.mod_historic._mod_historic_file_path", {"return_value": root / "mod_historic.json"}),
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


class SavedModSelectionTests(SavedModCase):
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


class ModsToRefreshTests(SavedModCase):
    """A mod prepared for another game version (a game or Rose update since)
    is shown as needing a refresh, cannot be selected, and is refreshed when
    the user asks, outside champion select."""

    def setUp(self):
        super().setUp()
        self.stale = {"Rift.fantome", "Arcane Ezreal.fantome"}
        self.placed = []

        def place_now(path, progress=None):
            self.placed.append(Path(path).name)
            self.stale.discard(Path(path).name)
            return SimpleNamespace(placed=True, left_out=[])

        self.injector.backend = SimpleNamespace(
            needs_refresh=lambda path: Path(path).name in self.stale, place_now=place_now)
        self.handler.shared_state.phase = "Lobby"
        patcher = patch("injection.core.backend.stored_mods",
                        return_value=[self.skin, self.storage.mods_root / "maps" / "Rift.fantome"])
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_refresh(self, payload):
        with patch("pengu.communication.message_handler.threading.Thread") as thread:
            self.handler._handle_refresh_mods(payload)
            if thread.call_args is not None:
                thread.call_args.kwargs["target"]()  # the background work, here and now

    def test_the_lists_say_which_mods_need_a_refresh(self):
        self.handler._handle_request_skin_mods({"skinId": 81020, "championId": 81})
        self.assertEqual([m["needsRefresh"] for m in self.sent[-1]["mods"]], [True])
        maps = {m["name"]: m["needsRefresh"] for m in self.handler._listed_mods("maps")}
        self.assertTrue(maps["Rift"])
        self.stale.clear()
        self.assertFalse(self.handler._listed_mods("maps")[0]["needsRefresh"])

    def test_a_mod_that_needs_a_refresh_cannot_be_selected(self):
        result = self.select_skin("Arcane Ezreal")
        self.assertFalse(result["success"])
        self.assertIn("refresh", result["error"])
        self.assertIsNone(self.handler.shared_state.selected_custom_mod)

        self.handler._handle_select_one_mod("map", {"mapId": "maps/Rift.fantome", "mapData": {"id": "maps/Rift.fantome"}})
        self.assertFalse(getattr(self.handler.shared_state, "selected_map_mods", None))

    def test_refreshing_makes_it_selectable_again(self):
        self.run_refresh({"ids": ["skins/81000/Arcane Ezreal.fantome"]})
        self.assertEqual(self.placed, ["Arcane Ezreal.fantome"])
        result = next(m for m in self.sent if m["type"] == "mods-refresh-result")
        self.assertEqual((result["success"], result["refreshed"], result["failed"]), (True, 1, []))
        self.assertEqual([m["name"] for m in self.sent[-1]["mods"]], ["Rift"])  # what is left to refresh
        self.assertTrue(self.select_skin("Arcane Ezreal")["success"])

    def test_refresh_all_does_the_mods_that_need_it(self):
        self.run_refresh({"all": True})
        self.assertEqual(sorted(self.placed), ["Arcane Ezreal.fantome", "Rift.fantome"])
        self.assertEqual(self.sent[-1], {"type": "mods-refresh-state", "mods": [], "running": False, "allowed": True})

    def test_nothing_is_refreshed_in_champion_select_or_in_a_game(self):
        for phase in ("ChampSelect", "GameStart", "InProgress", "Reconnect"):
            with self.subTest(phase):
                self.handler.shared_state.phase = phase
                self.run_refresh({"all": True})
                self.assertEqual(self.placed, [])
                self.assertFalse(self.sent[-1]["success"])

    def test_a_refresh_stops_when_a_champion_select_begins(self):
        def place_now(path, progress=None):
            self.placed.append(Path(path).name)
            self.stale.discard(Path(path).name)
            self.handler.shared_state.phase = "ChampSelect"  # it began meanwhile
            return SimpleNamespace(placed=True, left_out=[])

        self.injector.backend.place_now = place_now
        self.run_refresh({"all": True})
        self.assertEqual(len(self.placed), 1)
        result = next(m for m in self.sent if m["type"] == "mods-refresh-result")
        self.assertTrue(result["stopped"])

    def test_a_refresh_the_user_stops_finishes_the_mod_it_is_on(self):
        def place_now(path, progress=None):
            self.placed.append(Path(path).name)
            self.stale.discard(Path(path).name)
            self.handler._handle_stop_mods_refresh({})  # Stop, while the first is refreshed
            return SimpleNamespace(placed=True, left_out=[])

        self.injector.backend.place_now = place_now
        self.run_refresh({"all": True})
        self.assertEqual(len(self.placed), 1)
        progress = [m for m in self.sent if m["type"] == "mods-refresh-progress"]
        self.assertEqual([(m["done"], m["total"], m["stopping"]) for m in progress], [(0, 2, False), (0, 2, True)])
        result = next(m for m in self.sent if m["type"] == "mods-refresh-result")
        self.assertEqual((result["refreshed"], result["total"], result["stopped"], result["stoppedBy"]),
                         (1, 2, True, "user"))
        self.assertEqual(len(self.sent[-1]["mods"]), 1)  # the other still needs it
        # The next refresh is not stopped by the last one's Stop
        self.injector.backend.place_now = lambda path, progress=None: self.stale.discard(Path(path).name) or SimpleNamespace(placed=True)
        self.run_refresh({"all": True})
        self.assertEqual(self.sent[-1]["mods"], [])

    def test_stop_without_a_refresh_does_nothing(self):
        self.handler._handle_stop_mods_refresh({})
        self.assertEqual(self.sent, [])
        self.assertFalse(self.handler._refresh_stop_asked)

    def test_a_running_refresh_tells_how_far_it_is(self):
        seen = []

        def place_now(path, progress=None):
            seen.append(self.handler._refresh_state())
            self.stale.discard(Path(path).name)
            return SimpleNamespace(placed=True, left_out=[])

        self.injector.backend.place_now = place_now
        self.run_refresh({"all": True})
        self.assertEqual([(s["running"], s["progress"]["done"], s["progress"]["total"]) for s in seen],
                         [(True, 0, 2), (True, 1, 2)])
        self.assertNotIn("progress", self.sent[-1])

    def test_the_mods_of_every_game_go_first_and_the_saved_selection_is_restored(self):
        """A champion's mod is then placed around them, and the wheel counts
        them before it is opened"""
        order = []

        def place_now(path, progress=None):
            order.append(Path(path).name)
            self.stale.discard(Path(path).name)
            return SimpleNamespace(placed=True, left_out=[])

        self.injector.backend.place_now = place_now
        self.handler.shared_state.selected_map_mods = {}
        from utils.core import mod_historic
        self.assertEqual(mod_historic._mod_historic_file_path().parent, self.storage.mods_root.parent)
        with patch("utils.core.mod_historic.get_historic_map_mods", return_value={11: "maps/Rift.fantome"}):
            self.run_refresh({"all": True})
        self.assertEqual(order, ["Rift.fantome", "Arcane Ezreal.fantome"])
        types = [m["type"] for m in self.sent]
        self.assertLess(types.index("maps-response"), types.index("mods-refresh-result"))
        told = next(m for m in self.sent if m["type"] == "maps-response")
        self.assertEqual(told["selected"], {"11": "maps/Rift.fantome"})
        # Asked for before the champion's mod is refreshed
        skin_progress = next(i for i, m in enumerate(self.sent)
                             if m["type"] == "mods-refresh-progress" and m["name"] == "Arcane Ezreal")
        self.assertLess(types.index("maps-response"), skin_progress)

    def test_a_path_outside_the_mods_folder_is_not_refreshed(self):
        self.run_refresh({"ids": ["../../outside.fantome", "skins/81000/nothing.fantome"]})
        self.assertEqual(self.placed, [])


class AddedModNotesTests(SavedModCase):
    """What the card after adding a mod is told: every part left out counts,
    so a mod that will miss parts is never shown as one that will work"""

    def notes(self, result):
        self.injector.backend = SimpleNamespace(place_now=lambda path, progress=None: result)
        return self.handler._prepare_added_mod(self.skin)

    def test_every_file_left_out_counts(self):
        result = SimpleNamespace(placed=True, left_out=[
            "x.fantome: left out 0x81e4e701edeccda1: it does not fit and nothing names it",
            "x.fantome: left out ASSETS/Sounds/a.bnk (15,211 B): no slot holds it",
        ])
        self.assertEqual(self.notes(result), {"leftOut": 2})

    def test_a_mod_placed_whole_has_no_note(self):
        self.assertEqual(self.notes(SimpleNamespace(placed=True, left_out=[])), {})

    def test_a_mod_nothing_of_which_places_is_unusable(self):
        self.assertEqual(self.notes(SimpleNamespace(placed=False, left_out=["left out all"])), {"unusable": True})


class MapModsPerMapTests(unittest.TestCase):
    """A map mod is for one map, picked when it is added, and one is selected per map"""

    def setUp(self):
        from state.core.shared_state import SharedState

        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.storage = ModStorageService(self.root / "mods")
        self.packages = self.root / "downloads"
        self.packages.mkdir()
        self.mods_dir = self.root / "injection" / "mods"
        self.mods_dir.mkdir(parents=True)
        self.handler = MessageHandler.__new__(MessageHandler)
        self.handler.mod_storage = self.storage
        self.handler.injection_manager = SimpleNamespace(injector=SimpleNamespace(mods_dir=self.mods_dir))
        self.handler.skin_scraper = None
        self.handler.port = 50000
        self.handler.shared_state = SharedState()
        self.sent = []
        self.handler._send_response = lambda message: self.sent.append(json.loads(message))
        patcher = patch("injection.mods.mod_source.link_or_extract",
                        side_effect=lambda source, dest, cache_dir=None: dest.write_bytes(b"linked"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def package(self, name, *wads):
        path = self.packages / f"{name}.fantome"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("META/info.json", json.dumps({"Name": name}))
            for wad in wads:
                archive.writestr(f"WAD/{wad}", b"wad")
        return path

    def add(self, name, *wads, map_id=None):
        with patch("pengu.communication.message_handler._choose_mod_files",
                   return_value=[self.package(name, *wads)]):
            self.handler._handle_add_custom_mods_category_selected({"category": "maps", "mapId": map_id})
        return self.sent[-1]

    def listed(self):
        self.handler._handle_request_maps({})
        return self.sent[-1]

    def select(self, name):
        entry = next(m for m in self.listed()["maps"] if m["name"] == name)
        self.handler.handle_message(json.dumps({"type": "select-map", "mapId": entry["id"], "mapData": entry}))

    def test_a_map_mod_is_for_the_map_picked_when_it_is_added(self):
        self.add("Fog", "Common.wad.client", map_id=12)  # its files name no map

        fog = next(m for m in self.listed()["maps"] if m["name"] == "Fog")
        self.assertEqual((fog["map"], fog["mapName"]), (12, "ARAM"))

    def test_a_map_is_offered_under_its_own_game_mode_s_name_and_emblem(self):
        """The client lists a map once per mode played on it: its own is the default one"""
        def row(map_id, mode_name, default, icon="x"):
            return {"id": map_id, "name": "Random map", "gameModeName": mode_name, "isDefault": default,
                    "assets": {"game-select-icon-default": f"lol-game-data/{icon}-default.png",
                               "game-select-icon-hover": f"lol-game-data/{icon}-hover.png"}}
        rows = [row(12, "King Poro", False), row(12, "ARAM", True, "aram"), row(12, "A rotating mode", False),
                row(11, "Doom Bots", False), row(11, "Summoner's Rift", True, "rift")]
        self.handler.skin_scraper = SimpleNamespace(lcu=SimpleNamespace(ok=True, get=lambda path, timeout=None: rows))

        maps = {m["id"]: m for m in self.handler._game_maps()}

        self.assertEqual(maps[12], {"id": 12, "name": "ARAM", "icon": "/lol-game-data/aram-default.png",
                                    "iconHover": "/lol-game-data/aram-hover.png"})
        self.assertEqual(maps[11]["name"], "Summoner's Rift")
        self.assertEqual(maps[30], {"id": 30, "name": "Arena", "icon": "", "iconHover": ""})  # the client said nothing of it

    def test_a_map_mod_whose_files_are_for_another_map_goes_to_that_map_and_says_so(self):
        answer = self.add("Winter Rift", "Map11.wad.client", map_id=30)

        self.assertEqual(answer["imported"][0]["notes"], {"madeFor": "Summoner's Rift"})
        self.assertEqual(next(m for m in self.listed()["maps"] if m["name"] == "Winter Rift")["map"], 11)

    def test_one_map_mod_is_selected_per_map(self):
        from utils.core.mod_historic import get_historic_map_mods

        self.add("Winter Rift", "Map11.wad.client", map_id=11)
        self.add("Night Rift", "Map11.wad.client", map_id=11)
        self.add("Abyss", "Map12.wad.client", map_id=12)
        state = self.handler.shared_state

        self.select("Winter Rift")
        self.select("Abyss")
        self.assertEqual({k: v["mod_name"] for k, v in state.selected_map_mods.items()},
                         {11: "Winter Rift", 12: "Abyss"})
        # The injection reads the one of the game's map: the Rift's before a lobby says otherwise
        self.assertEqual(state.selected_map_mod["mod_name"], "Winter Rift")
        state.current_map_id = 12
        self.assertEqual(state.selected_map_mod["mod_name"], "Abyss")
        state.current_map_id = 30
        self.assertIsNone(state.selected_map_mod)

        self.select("Night Rift")  # another of the Rift's: it replaces the Rift's only
        self.assertEqual({k: v["mod_name"] for k, v in state.selected_map_mods.items()},
                         {11: "Night Rift", 12: "Abyss"})
        self.assertEqual(self.listed()["selected"], {"11": "maps/Night Rift.fantome", "12": "maps/Abyss.fantome"})
        self.assertEqual(get_historic_map_mods(), {11: "maps/Night Rift.fantome", 12: "maps/Abyss.fantome"})

        self.handler.handle_message(json.dumps({"type": "select-map", "mapId": None, "gameMapId": 12}))
        self.assertEqual(list(state.selected_map_mods), [11])
        self.assertEqual(get_historic_map_mods(), {11: "maps/Night Rift.fantome"})

    def test_the_map_mods_remembered_are_selected_again_each_for_its_map(self):
        from utils.core.mod_historic import write_historic_map_mod

        self.add("Winter Rift", "Map11.wad.client", map_id=11)
        self.add("Abyss", "Map12.wad.client", map_id=12)
        write_historic_map_mod(11, "maps/Winter Rift.fantome")
        write_historic_map_mod(12, "maps/Abyss.fantome")

        self.assertEqual(self.listed()["selected"], {"11": "maps/Winter Rift.fantome", "12": "maps/Abyss.fantome"})


if __name__ == "__main__":
    unittest.main()
